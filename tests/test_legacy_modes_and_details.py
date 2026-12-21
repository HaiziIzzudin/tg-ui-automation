"""Input modes and detailed preview for legacy participant recording sorting."""

import io
import os
import subprocess
from pathlib import Path

import pytest

import sort_legacy_participant_recordings as sorter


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


def test_person_folder_mode_scans_only_immediate_regular_files_and_uses_output_root(
    tmp_path,
):
    archive = tmp_path / "archive"
    alice = archive / "Alice"
    _empty(
        archive,
        "Loose_240601_120000.mp4",
        "Alice/Alice_240601_235000.mp4",
        "Alice/Alice_240602_005000.mp4",
        "Alice/notes.txt",
        "Alice/Nested/Alice_240601_130000.mp4",
        "Bob/Alice_240601_140000.mp4",
        "Alice/Sub/other.txt",
    )
    out = tmp_path / "Out"
    out.mkdir()
    before = _snapshot(tmp_path)

    code, text, err = _run(
        ["--preview", "--person-folder", str(alice), "--output-root", str(out)],
        interactive=False,
    )

    assert code == 0, err
    assert err == ""
    assert str(alice) in text
    assert str(out) in text
    assert "2 clip" in text
    assert "1 appearance" in text
    assert "not a legacy Clip filename: 1" in text
    assert "nested folder not scanned" not in text
    assert "Loose" not in text
    assert "Bob" not in text
    assert _snapshot(tmp_path) == before


def test_person_folder_requires_exact_on_disk_folder_name_case(tmp_path):
    folder = tmp_path / "archive" / "alice"
    _empty(
        folder,
        "Alice_240601_120000.mp4",
        "alice_240601_130000.mp4",
    )
    out = tmp_path / "Out"
    out.mkdir()
    argv = ["--preview", "--person-folder", str(folder), "--output-root", str(out)]

    code, text, err = _run(argv, interactive=False)
    assert code == 0, err
    assert "1 clip" in text
    assert "username 'Alice' does not match folder 'alice': 1" in text

    code_detail, detail, err_detail = _run(argv + ["--show-files"], interactive=False)
    assert code_detail == 0, err_detail
    mismatch_source = str(folder / "Alice_240601_120000.mp4")
    mismatch_line = next(
        line for line in detail.splitlines() if mismatch_source in line
    )
    assert "does not match folder 'alice'" in mismatch_line
    assert str(
        out / "Recordings-20240601" / "alice" / "Alice_240601_120000.mp4"
    ) not in detail
    expected = str(
        out / "Recordings-20240601" / "alice" / "alice_240601_130000.mp4"
    )
    assert expected in detail


def test_wrong_case_typed_person_folder_or_output_root_exits_2_not_mass_excludes(
    tmp_path,
):
    folder = tmp_path / "archive" / "Alice"
    _empty(folder, "Alice_240601_120000.mp4")
    out = tmp_path / "Out"
    out.mkdir()
    wrong_person = str(tmp_path / "archive" / "alice")
    wrong_output = str(tmp_path / "out")
    for args in (
        ["--preview", "--person-folder", wrong_person, "--output-root", str(out)],
        ["--preview", "--person-folder", str(folder), "--output-root", wrong_output],
    ):
        code, text, err = _run(args, interactive=False)
        assert code == 2, args
        assert "spelled" in err
        assert "Legacy participant recording filing plan" not in text


def test_person_folder_preserves_unicode_name_and_destination(tmp_path):
    name = "Ana_Maria_🎥_日本 語"
    person = tmp_path / "archive" / name
    filename = f"{name}_240601_235000.mp4"
    _empty(person, filename)
    out = tmp_path / "Out"
    out.mkdir()
    before = _snapshot(tmp_path)

    code, text, err = _run(
        [
            "--preview",
            "--person-folder",
            str(person),
            "--output-root",
            str(out),
            "--show-files",
        ],
        interactive=False,
    )

    assert code == 0, err
    expected = out / "Recordings-20240601" / name / filename
    assert str(expected) in text
    assert name in text
    assert _snapshot(tmp_path) == before


def test_person_folder_never_lists_nested_or_neighbor_folders(tmp_path, monkeypatch):
    archive = tmp_path / "archive"
    alice = archive / "Alice"
    _empty(
        archive,
        "Alice/Alice_240601_120000.mp4",
        "Alice/Nested/deep.txt",
        "Bob/Bob_240601_120000.mp4",
    )
    out = tmp_path / "Out"
    out.mkdir()
    before = _snapshot(tmp_path)
    real_scandir = os.scandir
    blocked = {
        os.path.abspath(str(alice / "Nested")),
        os.path.abspath(str(archive / "Bob")),
    }

    def broken_scandir(path):
        if os.path.abspath(str(path)) in blocked:
            raise PermissionError("should not list out-of-scope folder")
        return real_scandir(path)

    monkeypatch.setattr("core.legacy_scan.os.scandir", broken_scandir)

    code, text, err = _run(
        ["--preview", "--person-folder", str(alice), "--output-root", str(out)],
        interactive=False,
    )

    monkeypatch.undo()
    assert code == 0, err
    assert "Alice" in text
    assert "Bob" not in text
    assert _snapshot(tmp_path) == before


def test_show_files_in_archive_mode_lists_pairs_and_individual_exclusions(tmp_path):
    _empty(
        tmp_path,
        "Alice_240601_235000.mp4",
        "Alice_240602_005000.mp4",
        "Alice/Alice_240602_010000.mp4",
        "Alice/Bob_240602_010000.mp4",
        "notes.txt",
        "Alice/Nested/deep.txt",
        "Recordings-20240101/readme.txt",
    )
    before = _snapshot(tmp_path)

    code_summary, summary, err_summary = _run(
        ["--preview", str(tmp_path)], interactive=False
    )
    code_detail, detail, err_detail = _run(
        ["--preview", str(tmp_path), "--show-files"], interactive=False
    )

    assert code_summary == 0, err_summary
    assert code_detail == 0, err_detail
    assert "Alice_240601_235000.mp4" not in summary
    assert "Recordings-20240601" not in summary
    summary_lines = summary.splitlines()
    detail_lines = detail.splitlines()
    for line in summary_lines:
        assert line in detail_lines

    source_one = str(tmp_path / "Alice_240601_235000.mp4")
    deadline_one = str(
        tmp_path
        / "Recordings-20240601"
        / "Alice"
        / "Alice_240601_235000.mp4"
    )
    source_two = str(tmp_path / "Alice" / "Alice_240602_010000.mp4")
    deadline_two = str(
        tmp_path
        / "Recordings-20240601"
        / "Alice"
        / "Alice_240602_010000.mp4"
    )
    assert any(
        source_one in line and deadline_one in line for line in detail_lines
    )
    assert any(
        source_two in line and deadline_two in line for line in detail_lines
    )
    notes_line = next(line for line in detail_lines if str(tmp_path / "notes.txt") in line)
    assert "not a legacy Clip filename" in notes_line
    mismatch_source = str(tmp_path / "Alice" / "Bob_240602_010000.mp4")
    mismatch_destination = str(
        tmp_path
        / "Recordings-20240601"
        / "Alice"
        / "Bob_240602_010000.mp4"
    )
    mismatch_line = next(
        line for line in detail_lines if mismatch_source in line
    )
    assert "does not match folder 'Alice'" in mismatch_line
    assert mismatch_destination not in detail
    assert "Recordings-20240101" not in detail
    assert _snapshot(tmp_path) == before


def test_show_files_in_person_mode_shows_same_plan_pairs_and_exclusions(tmp_path):
    person = tmp_path / "archive" / "Alice"
    _empty(
        person,
        "Alice_240601_235000.mp4",
        "Alice_240602_005000.mp4",
        "Bob_240601_120000.mp4",
        "notes.txt",
    )
    out = tmp_path / "Out"
    out.mkdir()
    before = _snapshot(tmp_path)
    argv = ["--preview", "--person-folder", str(person), "--output-root", str(out)]

    code_summary, summary, err_summary = _run(argv, interactive=False)
    code_detail, detail, err_detail = _run(
        argv + ["--show-files"], interactive=False
    )

    assert code_summary == 0, err_summary
    assert code_detail == 0, err_detail
    detail_lines = detail.splitlines()
    for line in summary.splitlines():
        assert line in detail_lines

    source = str(person / "Alice_240601_235000.mp4")
    destination = str(
        out
        / "Recordings-20240601"
        / "Alice"
        / "Alice_240601_235000.mp4"
    )
    assert any(source in line and destination in line for line in detail_lines)
    mismatch_source = str(person / "Bob_240601_120000.mp4")
    mismatch_destination = str(
        out / "Recordings-20240601" / "Alice" / "Bob_240601_120000.mp4"
    )
    mismatch_line = next(
        line for line in detail_lines if mismatch_source in line
    )
    assert "does not match folder 'Alice'" in mismatch_line
    assert mismatch_destination not in detail
    assert _snapshot(tmp_path) == before


def test_show_files_does_not_change_exit_rules_or_plan(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice/Alice_240601_120000.mp4")
    out = tmp_path / "Out"
    out.mkdir()
    argv = ["--person-folder", str(archive / "Alice"), "--output-root", str(out)]

    code_plain, plain, _ = _run(argv, interactive=False)
    code_detail, detail, _ = _run(argv + ["--show-files"], interactive=False)
    code_preview, preview, _ = _run(
        argv + ["--show-files", "--preview"], interactive=False
    )

    assert code_plain == 1
    assert code_preview == 0
    assert "nothing was moved" in detail.lower()
    assert "nothing was moved" in preview.lower()
    for line in plain.splitlines():
        assert line in detail.splitlines()


def test_invalid_mode_combinations_exit_2_without_prompt(tmp_path):
    archive = tmp_path / "archive"
    _empty(archive, "Alice_240601_120000.mp4")
    out = tmp_path / "Out"
    out.mkdir()
    cases = [
        [
            "--preview",
            str(archive),
            "--person-folder",
            str(archive),
            "--output-root",
            str(out),
        ],
        ["--preview", str(archive), "--output-root", str(out)],
        ["--preview", "--output-root", str(out)],
        ["--preview", "--person-folder", str(archive)],
    ]
    for argv in cases:
        code, text, err = _run(argv, stdin_text="", interactive=True)
        assert code == 2, argv
        assert err
        assert "Folder path:" not in text
        assert "Legacy participant recording filing plan" not in text


def test_output_root_must_exist_be_folder_and_outside_person_folder(tmp_path):
    archive = tmp_path / "archive"
    person = archive / "Alice"
    _empty(person, "Alice_240601_120000.mp4")
    (person / "inside").mkdir()
    not_a_folder = tmp_path / "afile.txt"
    not_a_folder.write_text("x", encoding="utf-8")
    cases = [
        tmp_path / "missing",
        not_a_folder,
        person,
        person / "inside",
        person / ".." / "Alice",
    ]
    for bad in cases:
        code, text, err = _run(
            [
                "--preview",
                "--person-folder",
                str(person),
                "--output-root",
                str(bad),
            ],
            interactive=False,
        )
        assert code == 2, bad
        assert err
        assert "Legacy participant recording filing plan" not in text

    code, text, err = _run(
        [
            "--preview",
            "--person-folder",
            str(person),
            "--output-root",
            str(archive),
            "--show-files",
        ],
        interactive=False,
    )
    assert code == 0, err
    destination = (
        archive
        / "Recordings-20240601"
        / "Alice"
        / "Alice_240601_120000.mp4"
    )
    assert str(destination) in text


def test_day_folder_and_immediate_child_rejected_for_person_and_output_roots(
    tmp_path,
):
    day = tmp_path / "Recordings-20241399"
    day_child = day / "Alice"
    _empty(day_child, "Alice_240601_120000.mp4")
    person = tmp_path / "archive" / "Alice"
    _empty(person, "Alice_240601_120000.mp4")
    out = tmp_path / "Out"
    out.mkdir()

    for bad_source in (day, day_child):
        code, _, err = _run(
            [
                "--preview",
                "--person-folder",
                str(bad_source),
                "--output-root",
                str(out),
            ],
            interactive=False,
        )
        assert code == 2
        assert err

    for bad_output in (day, day_child):
        code, _, err = _run(
            [
                "--preview",
                "--person-folder",
                str(person),
                "--output-root",
                str(bad_output),
            ],
            interactive=False,
        )
        assert code == 2
        assert err


def test_special_path_forms_rejected_for_both_person_and_output_roots(tmp_path):
    person = tmp_path / "archive" / "Alice"
    _empty(person, "Alice_240601_120000.mp4")
    out = tmp_path / "Out"
    out.mkdir()
    bad_person_forms = [
        "\\\\?\\" + str(person),
        "\\\\.\\" + str(person),
        "\\\\server\\share\\Alice",
        str(person) + ":stream",
        "\\Old Recordings",
        "\\Alice",
    ]
    bad_output_forms = [
        "\\\\?\\" + str(out),
        "\\\\.\\" + str(out),
        "\\\\server\\share\\Out",
        str(out) + ":stream",
        "\\Old Recordings",
        "\\Out",
    ]
    for bad in bad_person_forms:
        code, _, err = _run(
            [
                "--preview",
                "--person-folder",
                bad,
                "--output-root",
                str(out),
            ],
            interactive=False,
        )
        assert code == 2
        assert err
    for bad in bad_output_forms:
        code, _, err = _run(
            [
                "--preview",
                "--person-folder",
                str(person),
                "--output-root",
                bad,
            ],
            interactive=False,
        )
        assert code == 2
        assert err


def _make_junction(link: Path, target: Path):
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        pytest.skip("could not create junction on this machine")
    return link


def test_linked_output_root_or_component_rejected(tmp_path):
    person = tmp_path / "archive" / "Alice"
    _empty(person, "Alice_240601_120000.mp4")
    outside = tmp_path / "real_out"
    outside.mkdir()
    (outside / "child").mkdir()
    link = _make_junction(tmp_path / "link_out", outside)

    for target in (link, link / "child"):
        code, _, err = _run(
            [
                "--preview",
                "--person-folder",
                str(person),
                "--output-root",
                str(target),
            ],
            interactive=False,
        )
        assert code == 2
        assert err
