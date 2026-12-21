"""Exact username handling and local destination checks for legacy sorting."""

import io
import os
from pathlib import Path

import pytest

import sort_legacy_participant_recordings as sorter
from core.legacy_destination_checks import DestinationProbe, build_checked_plan
from core.legacy_preview import render_summary
from core.legacy_scan import scan_archive, validate_source_folder


class FakeClock:
    def __init__(self, now=100.0):
        self.now = now
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _empty(root: Path, *relative_names):
    for relative in relative_names:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")


def _snapshot(root: Path):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def _run(
    argv,
    stdin_text="",
    interactive=False,
    recycle_folder=None,
    **kwargs,
):
    out = io.StringIO()
    err = io.StringIO()
    clock = FakeClock()
    code = sorter.main(
        argv,
        stdin=io.StringIO(stdin_text),
        stdout=out,
        stderr=err,
        interactive=interactive,
        clock=clock,
        sleep=clock.sleep,
        recycle_folder=recycle_folder if recycle_folder is not None else (lambda path: None),
        **kwargs,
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


def test_archive_preview_and_apply_keep_case_variants_in_distinct_day_folders(
    tmp_path,
):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240101_120000.mp4",
        "alice_240102_120000.mp4",
    )
    before = _snapshot(archive)

    code, preview, err = _run(
        ["--preview", "--show-files", str(archive)], interactive=False
    )
    assert code == 0, preview + err
    assert err == ""
    assert "Blocked" not in preview
    alice_destination = str(
        archive / "Recordings-20240101" / "Alice" / "Alice_240101_120000.mp4"
    )
    lowercase_destination = str(
        archive / "Recordings-20240102" / "alice" / "alice_240102_120000.mp4"
    )
    assert alice_destination in preview
    assert lowercase_destination in preview
    assert _snapshot(archive) == before

    moved = []
    code, out, err = _run(
        [str(archive)],
        stdin_text="MOVE\n",
        interactive=True,
        recycle_folder=moved.append,
    )
    assert code == 0, out + err
    assert err == ""
    assert "Move these 2 clips?" in out
    assert (archive / "Recordings-20240101" / "Alice" / "Alice_240101_120000.mp4").exists()
    assert (archive / "Recordings-20240102" / "alice" / "alice_240102_120000.mp4").exists()
    assert not (archive / "Alice_240101_120000.mp4").exists()
    assert not (archive / "alice_240102_120000.mp4").exists()
    assert moved == []


def test_distinguishable_straße_and_strasse_siblings_are_accepted_on_windows(
    tmp_path,
):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Straße_240101_100000.mp4",
        "Strasse_240101_110000.mp4",
    )
    code, preview, err = _run(
        ["--preview", "--show-files", str(archive)], interactive=False
    )
    assert code == 0, preview + err
    assert "Blocked" not in preview
    first = str(
        archive / "Recordings-20240101" / "Straße" / "Straße_240101_100000.mp4"
    )
    second = str(
        archive / "Recordings-20240101" / "Strasse" / "Strasse_240101_110000.mp4"
    )
    assert first in preview
    assert second in preview

    code, out, err = _run(
        [str(archive)], stdin_text="MOVE\n", interactive=True
    )
    assert code == 0, out + err
    assert (archive / "Recordings-20240101" / "Straße" / "Straße_240101_100000.mp4").exists()
    assert (archive / "Recordings-20240101" / "Strasse" / "Strasse_240101_110000.mp4").exists()


def test_existing_straße_sibling_does_not_block_planned_strasse_folder(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Strasse_240101_120000.mp4")
    (archive / "Recordings-20240101" / "Straße").mkdir(parents=True)
    code, out, err = _run(
        ["--preview", "--show-files", str(archive)], interactive=False
    )
    assert code == 0, out + err
    assert "Blocked" not in out
    expected = str(
        archive / "Recordings-20240101" / "Strasse" / "Strasse_240101_120000.mp4"
    )
    assert expected in out


def test_same_day_case_variants_under_one_parent_are_blocked_before_approval(
    tmp_path,
):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240101_100000.mp4",
        "alice_240101_110000.mp4",
    )
    before = _snapshot(archive)
    code, out, err = _run(
        [str(archive)], stdin_text="MOVE\n", interactive=True
    )
    assert code == 1, out + err
    assert "Blocked" in out
    assert "case" in out
    assert str(archive / "Recordings-20240101" / "Alice") in out
    assert str(archive / "Recordings-20240101" / "alice") in out
    assert "MOVE to continue" not in out
    assert _snapshot(archive) == before


class _CaseSensitiveProbe(DestinationProbe):
    """A stand-in destination whose new children are case-sensitive."""

    def __init__(self, sensitive_root):
        self.root = os.path.abspath(str(sensitive_root))

    def child_names_alias(self, parent_path, first, second):
        if first == second:
            return True
        if os.path.abspath(str(parent_path)).startswith(self.root):
            return False
        return super().child_names_alias(parent_path, first, second)


def test_case_sensitive_destination_accepts_case_variant_siblings(tmp_path):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240101_100000.mp4",
        "alice_240101_110000.mp4",
    )
    before = _snapshot(archive)
    plan = _plan_from(
        archive, archive, destination_probe=_CaseSensitiveProbe(archive)
    )
    assert plan.blockers == ()
    assert len(plan.eligible_appearances) == 2
    assert len(plan.eligible_clips) == 2
    destinations = {clip.destination_path for clip in plan.eligible_clips}
    assert destinations == {
        str(archive / "Recordings-20240101" / "Alice" / "Alice_240101_100000.mp4"),
        str(archive / "Recordings-20240101" / "alice" / "alice_240101_110000.mp4"),
    }
    assert "Blocked" not in render_summary(plan, show_files=True)
    assert _snapshot(archive) == before


def test_mixed_preview_lists_eligible_moves_and_held_appearances_separately(
    tmp_path,
):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240101_120000.mp4",
        "Bob_240101_120000.mp4",
        "Recordings-20240101/Bob/Bob_240101_120000.mp4",
    )
    occupied = archive / "Recordings-20240101" / "Bob" / "Bob_240101_120000.mp4"
    occupied.write_bytes(b"occupied")
    before = _snapshot(archive)

    code, out, err = _run(
        ["--preview", "--show-files", str(archive)], interactive=False
    )
    assert code == 0, out + err
    assert "Partial" in out
    assert "not an all-clear" in out.lower()
    source = str(archive / "Alice_240101_120000.mp4")
    destination = str(
        archive / "Recordings-20240101" / "Alice" / "Alice_240101_120000.mp4"
    )
    assert any(source in line and destination in line for line in out.splitlines())
    assert any(
        str(occupied) in line and "occupied" in line
        for line in out.splitlines()
    )
    assert "Bob" in out
    assert _snapshot(archive) == before
    assert occupied.read_bytes() == b"occupied"


def test_mixed_approval_moves_only_eligible_clips_and_reports_partial(tmp_path):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240101_120000.mp4",
        "Bob_240101_120000.mp4",
        "Recordings-20240101/Bob/Bob_240101_120000.mp4",
    )
    occupied = archive / "Recordings-20240101" / "Bob" / "Bob_240101_120000.mp4"
    occupied.write_bytes(b"occupied")

    code, out, err = _run(
        [str(archive)], stdin_text="MOVE\n", interactive=True
    )
    assert code == 1, out + err
    assert "Move these 1 clips?" in out
    assert "Moved: 1 clip(s)." in out
    assert "Held" in out
    assert "Done: all moves finished" not in out
    assert (archive / "Recordings-20240101" / "Alice" / "Alice_240101_120000.mp4").exists()
    assert not (archive / "Alice_240101_120000.mp4").exists()
    assert (archive / "Bob_240101_120000.mp4").exists()
    assert occupied.read_bytes() == b"occupied"


def test_named_mismatch_stays_in_archive_folder_and_is_reported(tmp_path):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice/Alice_240101_100000.mp4",
        "Alice/alice_240101_110000.mp4",
        "Alice/Bob_240101_120000.mp4",
    )
    before = _snapshot(archive)
    moved = []

    def fake_recycle(path):
        moved.append(path)
        os.rmdir(path)

    code, out, err = _run(
        ["--preview", "--show-files", str(archive)], interactive=False
    )
    assert code == 0, out + err
    assert "1 clip" in out
    accepted = str(
        archive / "Recordings-20240101" / "Alice" / "Alice_240101_100000.mp4"
    )
    assert accepted in out
    for bad in ("alice_240101_110000.mp4", "Bob_240101_120000.mp4"):
        source = str(archive / "Alice" / bad)
        line = next(line for line in out.splitlines() if source in line)
        assert "matches folder" in line or "match folder" in line
        assert "Recordings-20240101" not in line
    assert _snapshot(archive) == before

    code, out, err = _run(
        [str(archive)],
        stdin_text="MOVE\n",
        interactive=True,
        recycle_folder=fake_recycle,
    )
    assert code == 0, out + err
    assert (archive / "Recordings-20240101" / "Alice" / "Alice_240101_100000.mp4").exists()
    assert (archive / "Alice" / "alice_240101_110000.mp4").exists()
    assert (archive / "Alice" / "Bob_240101_120000.mp4").exists()
    assert not (archive / "Alice" / "Alice_240101_100000.mp4").exists()
    assert moved == []


def test_same_day_sibling_conflict_holds_only_its_appearances_and_safe_work_moves(
    tmp_path,
):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240101_100000.mp4",
        "alice_240101_110000.mp4",
        "Carol_240101_120000.mp4",
    )
    code, out, err = _run(
        ["--preview", "--show-files", str(archive)], interactive=False
    )
    assert code == 0, out + err
    assert "Partial" in out
    carol_destination = str(
        archive / "Recordings-20240101" / "Carol" / "Carol_240101_120000.mp4"
    )
    assert carol_destination in out
    assert str(archive / "Recordings-20240101" / "Alice") in out
    assert str(archive / "Recordings-20240101" / "alice") in out
    assert "case" in out

    code, out, err = _run(
        [str(archive)], stdin_text="MOVE\n", interactive=True
    )
    assert code == 1, out + err
    assert "Move these 1 clips?" in out
    assert "Moved: 1 clip(s). Pending: 0 clip(s). Held: 2 clip(s) not moved." in out
    assert "Partial" in out
    assert (archive / "Recordings-20240101" / "Carol" / "Carol_240101_120000.mp4").exists()
    assert not (archive / "Carol_240101_120000.mp4").exists()
    assert (archive / "Alice_240101_100000.mp4").exists()
    assert (archive / "alice_240101_110000.mp4").exists()
    assert not (archive / "Recordings-20240101" / "Alice").exists()
    assert not (archive / "Recordings-20240101" / "alice").exists()


def test_partial_approval_recycles_only_proved_empty_safe_source_folder(tmp_path):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice/Alice_240101_120000.mp4",
        "Bob/Bob_240101_120000.mp4",
        "Recordings-20240101/Bob/Bob_240101_120000.mp4",
    )
    recycled = []

    def fake_recycle(path):
        recycled.append(path)
        os.rmdir(path)

    code, out, err = _run(
        [str(archive)],
        stdin_text="MOVE\n",
        interactive=True,
        recycle_folder=fake_recycle,
    )
    assert code == 1, out + err
    assert recycled == [str(archive / "Alice")]
    assert not (archive / "Alice").exists()
    assert (archive / "Bob" / "Bob_240101_120000.mp4").exists()
    assert (archive / "Recordings-20240101" / "Alice" / "Alice_240101_120000.mp4").exists()
    assert "Sent folder to recycle bin:" in out
    assert str(archive / "Alice") in out


def test_named_mismatch_stays_in_explicit_person_folder_mode(tmp_path):
    archive = tmp_path / "archive"
    person = archive / "Alice"
    _empty(
        person,
        "Alice_240101_100000.mp4",
        "alice_240101_110000.mp4",
    )
    out_root = tmp_path / "Out"
    out_root.mkdir()
    before = _snapshot(archive)

    code, out, err = _run(
        [
            "--preview",
            "--show-files",
            "--person-folder",
            str(person),
            "--output-root",
            str(out_root),
        ],
        interactive=False,
    )
    assert code == 0, out + err
    assert "1 clip" in out
    expected = str(
        out_root / "Recordings-20240101" / "Alice" / "Alice_240101_100000.mp4"
    )
    assert expected in out
    mismatch = str(person / "alice_240101_110000.mp4")
    line = next(line for line in out.splitlines() if mismatch in line)
    assert "folder" in line and "Alice" in line
    assert str(out_root / "Recordings-20240101" / "Alice" / "alice_240101_110000.mp4") not in out
    assert _snapshot(archive) == before
