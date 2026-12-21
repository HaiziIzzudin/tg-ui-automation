"""Terminal preview and scan rules for legacy participant recording sorting."""

import io
import os
import subprocess
import sys
import datetime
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


def test_preview_positional_folder_prints_summary_and_is_read_only(tmp_path):
    _empty(
        tmp_path,
        "Alice_240601_235000.mp4",
        "Alice_240602_005000.mp4",
        "Bob_240601_120000.mp4",
        "unrelated.txt",
        "Alice/Alice_240602_030000.mp4",
        "Alice/Bob_240602_030000.mp4",
        "Alice/notes.txt",
        "Alice/Nested/deep.txt",
        "Recordings-20249999/Alice/Alice_240602_040000.mp4",
        "Recordings-20240101/readme.txt",
    )
    before = _snapshot(tmp_path)
    code, out, err = _run(["--preview", str(tmp_path)], interactive=False)
    assert code == 0
    assert err == ""
    assert str(tmp_path) in out
    assert "360 minutes" in out
    assert "6 hours" in out
    assert "Alice" in out and "Bob" in out
    assert "2024-06-01" in out
    assert "2024-06-01 23:50:00" in out
    assert "2024-06-02 03:00:00" in out
    assert "4 clip" in out
    assert "not a legacy Clip filename: 2" in out
    assert "nested folder not scanned: 1" in out
    assert "Recordings-20249999" not in out
    assert "Recordings-20240101" not in out
    assert "nothing was moved" in out.lower()
    assert _snapshot(tmp_path) == before


def test_preview_does_not_create_directories_or_reports(tmp_path):
    _empty(tmp_path, "Alice_240601_120000.mp4")
    before = _snapshot(tmp_path)
    code, out, _ = _run(["--preview", str(tmp_path)], interactive=False)
    assert code == 0
    assert _snapshot(tmp_path) == before
    assert list(tmp_path.iterdir()) == [tmp_path / "Alice_240601_120000.mp4"]


def test_preview_cli_entry_point_works_as_script(tmp_path):
    _empty(tmp_path, "Alice_240601_120000.mp4")
    before = _snapshot(tmp_path)
    script = Path(__file__).resolve().parent.parent / "sort_legacy_participant_recordings.py"
    result = subprocess.run(
        [sys.executable, str(script), "--preview", str(tmp_path)],
        input="",
        text=True,
        capture_output=True,
        cwd=str(Path(__file__).resolve().parent.parent),
    )
    assert result.returncode == 0, result.stderr
    assert "Alice" in result.stdout
    assert "nothing was moved" in result.stdout.lower()
    assert _snapshot(tmp_path) == before


def test_gap_override_splits_overnight_and_default_keeps_it(tmp_path):
    _empty(
        tmp_path,
        "Alice_240601_235000.mp4",
        "Alice_240602_045000.mp4",
    )
    code, default_out, _ = _run(["--preview", str(tmp_path)], interactive=False)
    assert code == 0
    assert "1 appearance" in default_out
    code, four_out, _ = _run(
        ["--preview", str(tmp_path), "--gap-minutes", "240"], interactive=False
    )
    assert code == 0
    assert "240 minutes" in four_out
    assert "2 appearance" in four_out
    assert "2024-06-01" in four_out
    assert "2024-06-02" in four_out


def test_exact_cutoff_stays_and_one_second_over_splits_in_preview(tmp_path):
    exact = tmp_path / "exact"
    over = tmp_path / "over"
    _empty(exact, "A_240101_235000.mp4", "A_240102_055000.mp4")
    _empty(over, "A_240101_235000.mp4", "A_240102_055001.mp4")
    code, out_exact, _ = _run(["--preview", str(exact)], interactive=False)
    assert code == 0
    assert "1 appearance" in out_exact
    code, out_over, _ = _run(["--preview", str(over)], interactive=False)
    assert code == 0
    assert "2 appearance" in out_over


def test_preview_crossing_year_boundary_and_same_date_gap(tmp_path):
    root = tmp_path / "year"
    _empty(
        root,
        "A_231231_233000.mp4",
        "A_240101_003000.mp4",
        "A_240101_120000.mp4",
    )
    code, out, _ = _run(["--preview", str(root)], interactive=False)
    assert code == 0
    assert "2 appearance" in out
    # Both first appearance clips are filed under 2023-12-31.
    assert "Recordings-20231231" not in out  # summary does not list destinations
    assert "1 clip" in out and "2 clip" in out


def test_preview_three_date_chain_flags_24_hours(tmp_path):
    root = tmp_path / "chain"
    starts = [
        datetime.datetime(2024, 1, 1, 23),
        datetime.datetime(2024, 1, 2, 4),
        datetime.datetime(2024, 1, 2, 9),
        datetime.datetime(2024, 1, 2, 14),
        datetime.datetime(2024, 1, 2, 19),
        datetime.datetime(2024, 1, 3, 0),
    ]
    _empty(root, *[f"A_{t:%y%m%d_%H%M%S}.mp4" for t in starts])
    code, out, _ = _run(["--preview", str(root)], interactive=False)
    assert code == 0
    assert "1 appearance" in out
    assert "25:00:00" in out
    assert "24 HOURS" in out.upper()


def test_missing_source_prompts_when_interactive_and_accepts_quoted_path(tmp_path):
    _empty(tmp_path, "Alice_240601_120000.mp4")
    code, out, err = _run(
        ["--preview"], stdin_text=f'  "{tmp_path}"  \n', interactive=True
    )
    assert code == 0
    assert "Alice" in out
    assert "nothing was moved" in out.lower()


def test_prompt_empty_input_cancels_without_changes(tmp_path):
    _empty(tmp_path, "Alice_240601_120000.mp4")
    before = _snapshot(tmp_path)
    code, out, err = _run(["--preview"], stdin_text="\n", interactive=True)
    assert code == 0
    assert "nothing was moved" in out.lower()
    assert _snapshot(tmp_path) == before


def test_noninteractive_preview_without_source_is_invalid_and_never_uses_cwd(tmp_path):
    _empty(tmp_path, "Alice_240601_120000.mp4")
    old_cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        code, out, err = _run(["--preview"], stdin_text="", interactive=False)
    finally:
        os.chdir(old_cwd)
    assert code == 2
    assert "Alice" not in out


@pytest.mark.parametrize("bad", ["0", "-5", "abc", "1.5", ""])
def test_invalid_gap_minutes_exits_2(tmp_path, bad):
    _empty(tmp_path, "Alice_240601_120000.mp4")
    argv = ["--preview", str(tmp_path)]
    if bad != "":
        argv += ["--gap-minutes", bad]
    else:
        argv += ["--gap-minutes", ""]
    code, out, err = _run(argv, interactive=False)
    assert code == 2


def test_nonexistent_or_file_source_exits_2(tmp_path):
    code, _, _ = _run(["--preview", str(tmp_path / "missing")], interactive=False)
    assert code == 2
    file = tmp_path / "A_240601_120000.mp4"
    file.write_bytes(b"")
    code, _, _ = _run(["--preview", str(file)], interactive=False)
    assert code == 2


def test_selected_day_folder_or_immediate_child_is_rejected(tmp_path):
    day = tmp_path / "Recordings-20241399"
    _empty(day, "A_240101_120000.mp4")
    day_child = day / "Alice"
    _empty(day_child, "Alice_240101_120000.mp4")
    for target in (day, day_child):
        code, _, err = _run(["--preview", str(target)], interactive=False)
        assert code == 2
        assert err


def test_special_path_forms_are_rejected(tmp_path):
    _empty(tmp_path, "Alice_240601_120000.mp4")
    for bad in (
        "\\\\?\\" + str(tmp_path),
        "\\\\.\\" + str(tmp_path),
        "\\\\server\\share\\Old",
        str(tmp_path) + ":stream",
        "\\Old Recordings",
        "\\foo",
    ):
        code, _, err = _run(["--preview", bad], interactive=False)
        assert code == 2


def test_wrong_case_supplied_source_root_or_component_exits_2_without_plan(tmp_path):
    archive = tmp_path / "Archive"
    _empty(archive / "Sub", "Alice_240601_120000.mp4")
    wrong_root = str(tmp_path / "archive")
    wrong_component = str(tmp_path / "Archive" / "sub")
    for bad in (wrong_root, wrong_component):
        code, out, err = _run(["--preview", bad], interactive=False)
        assert code == 2, bad
        assert "spelled" in err
        assert "Legacy participant recording filing plan" not in out


def test_relative_source_path_still_works(tmp_path, monkeypatch):
    archive = tmp_path / "Archive"
    _empty(archive, "Alice_240601_120000.mp4")
    monkeypatch.chdir(tmp_path)
    code, out, err = _run(["--preview", "Archive"], interactive=False)
    assert code == 0, err
    assert "Alice" in out


def test_prompt_reprompts_after_missing_path_until_existing(tmp_path):
    archive = tmp_path / "Archive"
    _empty(archive, "Alice_240601_120000.mp4")
    missing = tmp_path / "missing"
    code, out, err = _run(
        ["--preview"],
        stdin_text=f"{missing}\n\"{archive}\"\n",
        interactive=True,
    )
    assert code == 0, err
    assert out.count("Folder path:") == 2
    assert str(missing) not in out
    assert "Alice" in out
    assert "nothing was moved" in out.lower()


def test_prompt_reprompts_after_missing_path_and_empty_cancels(tmp_path):
    _empty(tmp_path, "Alice_240601_120000.mp4")
    before = _snapshot(tmp_path)
    code, out, err = _run(
        ["--preview"],
        stdin_text=f"{tmp_path / 'missing'}\n\n",
        interactive=True,
    )
    assert code == 0, err
    assert out.count("Folder path:") == 2
    assert "nothing was moved" in out.lower()
    assert "Legacy participant recording filing plan" not in out
    assert _snapshot(tmp_path) == before


def test_huge_gap_minutes_executes_nothing_and_prints_plain_error(tmp_path):
    _empty(tmp_path, "Alice_240601_120000.mp4")
    script = Path(__file__).resolve().parent.parent / "sort_legacy_participant_recordings.py"
    result = subprocess.run(
        [
            sys.executable,
            str(script),
            "--preview",
            str(tmp_path),
            "--gap-minutes",
            "999999999999999999999999",
        ],
        input="",
        text=True,
        capture_output=True,
        cwd=str(Path(__file__).resolve().parent.parent),
    )
    assert result.returncode == 2
    assert "too large" in result.stderr.lower()
    assert "Traceback" not in result.stderr
    assert "Legacy participant recording filing plan" not in result.stdout


def test_blocked_plan_and_ordinary_noninteractive_do_not_say_preview_only(tmp_path):
    archive = tmp_path / "archive"
    _empty(
        archive,
        "Alice_240601_120000.mp4",
        "Recordings-20240601/Alice/Alice_240601_120000.mp4",
    )
    code, out, _ = _run(["--preview", str(archive)], interactive=False)
    assert code == 1
    assert "Blocked: nothing was moved." in out
    assert "Preview only" not in out

    pending = tmp_path / "pending"
    _empty(pending, "Alice_240601_120000.mp4")
    code, out, _ = _run([str(pending)], interactive=False)
    assert code == 1
    assert "Nothing was moved." in out
    assert "Preview only" not in out


def test_ordinary_noninteractive_pending_exits_1_and_same_summary(tmp_path):
    _empty(tmp_path, "Alice_240601_120000.mp4")
    code_ordinary, out_ordinary, _ = _run([str(tmp_path)], interactive=False)
    code_preview, out_preview, _ = _run(["--preview", str(tmp_path)], interactive=False)
    assert code_preview == 0
    assert code_ordinary == 1
    assert out_ordinary.splitlines()[:-1] == out_preview.splitlines()[:-1]
    assert "nothing was moved" in out_preview.lower()
    assert out_preview.rstrip().endswith("Preview only: nothing was moved.")
    assert "Preview only" not in out_ordinary
    assert "nothing was moved" in out_ordinary.lower()


def test_ordinary_no_work_exits_0(tmp_path):
    (tmp_path / "notes.txt").write_text("hello", encoding="utf-8")
    code, out, _ = _run([str(tmp_path)], interactive=False)
    assert code == 0
    assert "No eligible legacy Clips" in out
    assert "not a legacy Clip filename: 1" in out


def test_folder_name_must_match_written_username_and_nested_folder_is_ignored(
    tmp_path,
):
    _empty(
        tmp_path,
        "Alice_240101_100000.mp4",
        "Alice/Alice_240101_110000.mp4",
        "Alice/Bob_240101_190000.mp4",
        "Alice/Nested/Alice_240101_150000.mp4",
    )
    code, out, _ = _run(
        ["--preview", str(tmp_path), "--show-files"], interactive=False
    )
    assert code == 0
    assert "2 clip" in out
    assert "1 appearance" in out
    assert "username 'Bob' does not match folder 'Alice': 1" in out
    assert "nested folder not scanned: 1" in out
    mismatch_source = str(tmp_path / "Alice" / "Bob_240101_190000.mp4")
    mismatch_line = next(
        line for line in out.splitlines() if mismatch_source in line
    )
    assert "does not match folder 'Alice'" in mismatch_line
    mismatch_destination = str(
        tmp_path
        / "Recordings-20240101"
        / "Alice"
        / "Bob_240101_190000.mp4"
    )
    assert mismatch_destination not in out
    matched_source = str(tmp_path / "Alice" / "Alice_240101_110000.mp4")
    matched_destination = str(
        tmp_path
        / "Recordings-20240101"
        / "Alice"
        / "Alice_240101_110000.mp4"
    )
    assert any(
        matched_source in line and matched_destination in line
        for line in out.splitlines()
    )


def test_directory_listing_failure_fails_planning_not_partial(tmp_path, monkeypatch):
    _empty(tmp_path, "Alice_240101_100000.mp4", "Alice/Alice_240101_110000.mp4")
    real_scandir = os.scandir
    child = str(tmp_path / "Alice")

    def broken_scandir(path):
        if os.path.abspath(str(path)) == os.path.abspath(child):
            raise PermissionError("denied")
        return real_scandir(path)

    monkeypatch.setattr("core.legacy_scan.os.scandir", broken_scandir)
    code, out, err = _run(["--preview", str(tmp_path)], interactive=False)
    assert code == 1
    assert "Alice" not in out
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


def test_linked_child_and_link_in_selected_path_are_not_followed(tmp_path):
    outside = tmp_path / "outside"
    _empty(outside, "Alice_240101_120000.mp4")
    archive = tmp_path / "archive"
    archive.mkdir()
    _empty(archive, "Bob_240101_120000.mp4")
    junction = _make_junction(archive / "Linked", outside)
    code, out, _ = _run(["--preview", str(archive)], interactive=False)
    assert code == 0
    assert "Bob" in out
    assert "Alice" not in out
    assert "linked entry skipped: 1" in out
    # Selecting a folder reached through a junction is rejected.
    via_junction = junction / "sub"
    outside_sub = outside / "sub"
    _empty(outside, "sub/Alice_240101_130000.mp4")
    code, _, err = _run(["--preview", str(via_junction)], interactive=False)
    assert code == 2
    assert err
