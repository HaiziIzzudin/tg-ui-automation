"""Read-only destination checks and plan observations for legacy sorting."""

import datetime
import io
import os
import subprocess
from pathlib import Path

import pytest

import sort_legacy_participant_recordings as sorter
from core.legacy_destination_checks import (
    DestinationProbe,
    build_checked_plan,
    inspect_destinations,
)
from core.legacy_plan import (
    ClipCandidate,
    DirectoryObservation,
    FileObservation,
    build_plan,
    group_appearances,
)
from core.legacy_scan import scan_archive, validate_source_folder


def _empty(root: Path, *relative_names):
    for relative in relative_names:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")


def _snapshot(root: Path):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def _run(argv, stdin_text="", interactive=False):
    out = io.StringIO()
    err = io.StringIO()
    code = sorter.main(
        argv,
        stdin=io.StringIO(stdin_text),
        stdout=out,
        stderr=err,
        interactive=interactive,
    )
    return code, out.getvalue(), err.getvalue()


def _plan_from(source: Path, output: Path, **kwargs):
    source_root, source_obs = validate_source_folder(str(source))
    scan = scan_archive(source_root, source_obs)
    return build_checked_plan(
        source_root=source_root,
        output_root=str(output),
        gap_minutes=360,
        candidates=scan.candidates,
        exclusions=scan.exclusions,
        source_root_observation=source_obs,
        output_root_observation=None,
        **kwargs,
    )


def _make_junction(link: Path, target: Path):
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        pytest.skip("could not create junction on this machine")
    return link


def test_exact_existing_day_and_person_folders_are_reused_without_blockers(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240101_120000.mp4")
    (archive / "Recordings-20240101" / "Alice").mkdir(parents=True)
    before = _snapshot(archive)

    code, out, err = _run(["--preview", str(archive)], interactive=False)
    assert code == 0
    assert err == ""
    assert "Blocked" not in out
    assert _snapshot(archive) == before

    plan = _plan_from(archive, archive)
    assert plan.blockers == ()
    assert len(plan.destination_observations) == 1
    obs = plan.destination_observations[0]
    assert obs.destination_path == (
        str(archive / "Recordings-20240101" / "Alice" / "Alice_240101_120000.mp4")
    )
    assert obs.day_folder_observation is not None
    assert obs.day_folder_observation.path == str(
        archive / "Recordings-20240101"
    )
    assert obs.person_folder_observation is not None
    assert obs.person_folder_observation.path == str(
        archive / "Recordings-20240101" / "Alice"
    )
    assert obs.day_folder_observation.inode != 0
    assert obs.person_folder_observation.inode != 0
    assert obs.existing_ancestor_path == str(
        archive / "Recordings-20240101" / "Alice"
    )
    assert obs.existing_ancestor_volume is not None
    assert obs.target_exists is False
    assert obs.target_observation is None


def test_occupied_target_same_name_and_size_is_blocked_exits_1_and_never_writes(
    tmp_path,
):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240101_120000.mp4",
        "Recordings-20240101/Alice/Alice_240101_120000.mp4",
    )
    before = _snapshot(archive)
    destination = archive / "Recordings-20240101" / "Alice" / "Alice_240101_120000.mp4"
    assert destination.stat().st_size == (archive / "Alice_240101_120000.mp4").stat().st_size

    code, out, err = _run(["--preview", str(archive)], interactive=False)
    assert code == 1
    assert "Blocked" in out
    assert str(destination) in out
    assert "occupied" in out
    assert "MOVE" not in out
    assert _snapshot(archive) == before

    code_ordinary, out_ordinary, _ = _run(
        [str(archive)], stdin_text="MOVE\n", interactive=True
    )
    assert code_ordinary == 1
    assert str(destination) in out_ordinary
    assert _snapshot(archive) == before

    plan = _plan_from(archive, archive)
    obs = plan.destination_observations[0]
    assert obs.target_exists is True
    assert obs.target_observation is not None
    assert obs.target_observation.file_type == "regular"
    assert obs.target_observation.size == 0
    assert obs.target_observation.inode != 0
    assert obs.target_observation.mtime_ns > 0


def test_two_planned_usernames_differing_only_by_case_are_accepted_on_distinct_dates(
    tmp_path,
):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240101_120000.mp4",
        "alice/alice_240102_120000.mp4",
    )
    code, out, _ = _run(
        ["--preview", "--show-files", str(archive)], interactive=False
    )
    assert code == 0
    assert "Blocked" not in out
    assert "Alice" in out and "alice" in out
    person_one = archive / "Recordings-20240101" / "Alice" / "Alice_240101_120000.mp4"
    person_two = archive / "Recordings-20240102" / "alice" / "alice_240102_120000.mp4"
    assert str(person_one) in out
    assert str(person_two) in out


def test_duplicate_exact_destination_is_blocked(tmp_path):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240101_120000.mp4",
        "Alice/Alice_240101_120000.mp4",
    )
    code, out, _ = _run(["--preview", str(archive)], interactive=False)
    assert code == 1
    assert "Blocked" in out
    destination = archive / "Recordings-20240101" / "Alice" / "Alice_240101_120000.mp4"
    assert str(destination) in out
    assert "same destination" in out or "more than one" in out


def test_destinations_differing_only_by_case_are_blocked(tmp_path):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240101_120000.mp4",
        "Alice/Alice_240101_120000.MP4",
    )
    code, out, _ = _run(["--preview", str(archive)], interactive=False)
    assert code == 1
    assert "Blocked" in out
    lower = archive / "Recordings-20240101" / "Alice" / "Alice_240101_120000.mp4"
    upper = archive / "Recordings-20240101" / "Alice" / "Alice_240101_120000.MP4"
    assert str(lower) in out
    assert str(upper) in out
    assert "case" in out


def test_wrong_case_existing_day_and_person_parents_are_blocked(tmp_path):
    day_case = tmp_path / "day_case"
    _empty(day_case, "Alice_240101_120000.mp4")
    (day_case / "recordings-20240101").mkdir()
    code, out, _ = _run(["--preview", str(day_case)], interactive=False)
    assert code == 1
    assert "spelled" in out
    assert str(day_case / "Recordings-20240101") in out

    person_case = tmp_path / "person_case"
    _empty(person_case, "Alice_240101_120000.mp4")
    (person_case / "Recordings-20240101" / "ALICE").mkdir(parents=True)
    code, out, _ = _run(["--preview", str(person_case)], interactive=False)
    assert code == 1
    assert "spelled" in out
    assert str(person_case / "Recordings-20240101" / "Alice") in out


def test_wrong_kind_destination_parents_are_blocked(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240101_120000.mp4")
    (archive / "Recordings-20240101").write_bytes(b"")
    code, out, _ = _run(["--preview", str(archive)], interactive=False)
    assert code == 1
    assert "not an ordinary folder" in out
    assert str(archive / "Recordings-20240101") in out

    archive2 = tmp_path / "archive2"
    _empty(archive2, "Alice_240101_120000.mp4")
    day = archive2 / "Recordings-20240101"
    day.mkdir()
    (day / "Alice").write_bytes(b"")
    code, out, _ = _run(["--preview", str(archive2)], interactive=False)
    assert code == 1
    assert "not an ordinary folder" in out
    assert str(day / "Alice") in out


def test_reserved_device_names_and_trailing_spaces_block(tmp_path):
    reserved = tmp_path / "reserved"
    _empty(reserved, "CON_240101_120000.mp4")
    code, out, _ = _run(["--preview", str(reserved)], interactive=False)
    assert code == 1
    assert "reserved Windows device name" in out
    assert str(reserved / "Recordings-20240101" / "CON") in out

    spaced = tmp_path / "spaced"
    _empty(spaced, "Ana _240101_120000.mp4")
    code, out, _ = _run(["--preview", str(spaced)], interactive=False)
    assert code == 1
    assert "ends with a space or dot" in out
    assert str(spaced / "Recordings-20240101" / "Ana ") in out


@pytest.mark.parametrize(
    "bad_char",
    ["<", ">", ":", '"', "|", "?", "*", "\x01", "/", "\\"],
)
def test_forbidden_characters_in_planned_components_block(tmp_path, bad_char):
    username = f"Bad{bad_char}Name"
    candidates = [
        ClipCandidate(
            source_path=str(tmp_path / f"{username}_240101_120000.mp4"),
            relative_path=f"{username}_240101_120000.mp4",
            username=username,
            filename=f"{username}_240101_120000.mp4",
            start=datetime.datetime(2024, 1, 1, 12, 0, 0),
        )
    ]
    plan = build_checked_plan(
        source_root=str(tmp_path),
        output_root=str(tmp_path),
        gap_minutes=360,
        candidates=candidates,
    )
    assert plan.blockers
    text = "\n".join(f"{b.path}: {b.reason}" for b in plan.blockers)
    assert "Windows forbids" in text or "control characters" in text
    assert "Recordings-20240101" in text


def test_trailing_dot_in_planned_username_blocks(tmp_path):
    candidates = [
        ClipCandidate(
            source_path=str(tmp_path / "Ana._240101_120000.mp4"),
            relative_path="Ana._240101_120000.mp4",
            username="Ana.",
            filename="Ana._240101_120000.mp4",
            start=datetime.datetime(2024, 1, 1, 12, 0, 0),
        )
    ]
    plan = build_checked_plan(
        source_root=str(tmp_path),
        output_root=str(tmp_path),
        gap_minutes=360,
        candidates=candidates,
    )
    assert any("ends with a space or dot" in b.reason for b in plan.blockers)


def test_junction_destination_component_is_blocked_and_not_followed(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240101_120000.mp4")
    outside = tmp_path / "outside"
    outside.mkdir()
    junction = _make_junction(archive / "Recordings-20240101", outside)
    before_archive = _snapshot(archive)
    before_outside = _snapshot(outside)

    code, out, _ = _run(["--preview", str(archive)], interactive=False)
    assert code == 1
    assert "Blocked" in out
    assert "link or junction" in out
    assert str(junction) in out
    assert _snapshot(archive) == before_archive
    assert _snapshot(outside) == before_outside


def test_output_root_junction_is_blocked(tmp_path):
    source = tmp_path / "source"
    _empty(source, "Alice_240101_120000.mp4")
    real_out = tmp_path / "real_out"
    real_out.mkdir()
    junction = _make_junction(tmp_path / "junction_out", real_out)
    plan = _plan_from(source, junction)
    assert plan.blockers
    text = "\n".join(f"{b.path}: {b.reason}" for b in plan.blockers)
    assert "link or junction" in text
    assert str(junction) in text


def test_special_output_root_text_is_blocked(tmp_path):
    candidates = [
        ClipCandidate(
            source_path=str(tmp_path / "Alice_240101_120000.mp4"),
            relative_path="Alice_240101_120000.mp4",
            username="Alice",
            filename="Alice_240101_120000.mp4",
            start=datetime.datetime(2024, 1, 1, 12, 0, 0),
        )
    ]
    clips, appearances = group_appearances(
        candidates, "\\\\?\\" + str(tmp_path), 360
    )
    from core.legacy_plan import LegacyPlan

    plan = LegacyPlan(
        source_root=str(tmp_path),
        output_root="\\\\?\\" + str(tmp_path),
        gap_minutes=360,
        clips=clips,
        appearances=appearances,
        exclusions=(),
    )
    blockers = inspect_destinations(plan).blockers
    assert blockers
    assert any("device or network path" in b.reason for b in blockers)


class _DifferentVolumeProbe(DestinationProbe):
    def __init__(self, source_prefix, output_prefix):
        self.source_prefix = os.path.abspath(str(source_prefix))
        self.output_prefix = os.path.abspath(str(output_prefix))

    def volume_key(self, path, st):
        absolute = os.path.abspath(str(path))
        if absolute.startswith(self.output_prefix):
            return 222
        if absolute.startswith(self.source_prefix):
            return 111
        return st.st_dev


def test_different_volume_blocks_with_stand_in_probe(tmp_path):
    source = tmp_path / "source"
    output = tmp_path / "output"
    _empty(source, "Alice_240101_120000.mp4")
    output.mkdir()
    probe = _DifferentVolumeProbe(source, output)
    plan = _plan_from(source, output, destination_probe=probe)
    assert plan.blockers
    text = "\n".join(f"{b.path}: {b.reason}" for b in plan.blockers)
    assert "different volume" in text
    assert str(output) in text
    assert plan.source_volume == 111
    assert plan.output_volume == 222
    assert plan.destination_observations
    assert plan.destination_observations[0].existing_ancestor_volume == 222


class _NonLocalVolumeProbe(DestinationProbe):
    def __init__(self, output_prefix):
        self.output_prefix = os.path.abspath(str(output_prefix))

    def is_local_volume(self, path, st):
        if os.path.abspath(str(path)).startswith(self.output_prefix):
            return False
        return True


def test_non_local_volume_blocks_with_stand_in_probe(tmp_path):
    source = tmp_path / "source"
    output = tmp_path / "output"
    _empty(source, "Alice_240101_120000.mp4")
    output.mkdir()
    plan = _plan_from(
        source, output, destination_probe=_NonLocalVolumeProbe(output)
    )
    assert any("local Windows drive" in b.reason for b in plan.blockers)


class _UnavailableScandirProbe(DestinationProbe):
    def __init__(self, fail_folder):
        self.fail_folder = os.path.abspath(str(fail_folder))

    def scandir_names(self, path):
        if os.path.abspath(str(path)) == self.fail_folder:
            raise PermissionError("denied")
        return super().scandir_names(path)


def test_unavailable_directory_check_is_a_blocker_not_a_crash(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240101_120000.mp4")
    plan = _plan_from(
        archive, archive, destination_probe=_UnavailableScandirProbe(archive)
    )
    assert plan.blockers
    assert any(
        "could not check" in b.reason or "denied" in b.reason
        for b in plan.blockers
    )
    assert any(str(archive) in b.path for b in plan.blockers)


class _AliasProbe(DestinationProbe):
    def __init__(self, day_folder, alias_name, real_name):
        self.day_folder = os.path.abspath(str(day_folder))
        self.alias_name = alias_name
        self.real_name = real_name

    def lstat(self, path):
        absolute = os.path.abspath(str(path))
        if absolute == os.path.join(self.day_folder, self.alias_name):
            return os.lstat(os.path.join(self.day_folder, self.real_name))
        return super().lstat(path)


def test_windows_alias_lookup_is_blocked_with_stand_in_probe(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "ALIC~1_240101_120000.mp4")
    day = archive / "Recordings-20240101"
    (day / "Alice").mkdir(parents=True)
    probe = _AliasProbe(day, "ALIC~1", "Alice")
    plan = _plan_from(archive, archive, destination_probe=probe)
    assert plan.blockers
    text = "\n".join(f"{b.path}: {b.reason}" for b in plan.blockers)
    assert "different spelling" in text
    assert "Windows alias" not in text
    assert str(day / "ALIC~1") in text


def test_wrong_case_supplied_roots_are_blocked_by_destination_checks(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240101_120000.mp4")
    candidate = ClipCandidate(
        source_path=str(archive / "Alice_240101_120000.mp4"),
        relative_path="Alice_240101_120000.mp4",
        username="Alice",
        filename="Alice_240101_120000.mp4",
        start=datetime.datetime(2024, 1, 1, 12, 0, 0),
    )
    wrong_root = str(tmp_path / "ARCHIVE")
    plan = build_checked_plan(
        source_root=wrong_root,
        output_root=wrong_root,
        gap_minutes=360,
        candidates=[candidate],
    )
    assert plan.blockers
    text = "\n".join(f"{b.path}: {b.reason}" for b in plan.blockers)
    assert "spelled" in text


def test_plan_exposes_source_metadata_and_directory_identities(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240101_120000.mp4")
    plan = _plan_from(archive, archive)
    assert plan.blockers == ()
    assert plan.source_root_observation is not None
    assert plan.source_root_observation.path == str(archive)
    assert plan.source_root_observation.inode != 0
    assert plan.output_root_observation is not None
    assert plan.output_root_observation.path == str(archive)
    assert plan.output_root_observation.inode == plan.source_root_observation.inode
    assert plan.source_volume is not None
    assert plan.output_volume == plan.source_volume
    clip = plan.clips[0]
    assert isinstance(clip.observation, FileObservation)
    assert clip.observation.file_type == "regular"
    assert clip.observation.size == 0
    assert clip.observation.mtime_ns > 0
    assert clip.observation.inode != 0
    assert clip.observation.device == plan.source_root_observation.device
    obs = plan.destination_observations[0]
    assert obs.day_folder_path == str(archive / "Recordings-20240101")
    assert obs.person_folder_path == str(archive / "Recordings-20240101" / "Alice")
    assert obs.day_folder_observation is None
    assert obs.person_folder_observation is None
    assert obs.existing_ancestor_path == str(archive)
    assert obs.existing_ancestor_volume == plan.output_volume
