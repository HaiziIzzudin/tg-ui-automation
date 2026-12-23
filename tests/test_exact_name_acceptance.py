"""Combined exact-username acceptance checks through the normal entry points.

These tests tie together the behavior of the Windows Daily Cleanup (both the
hand run and the automator's automatic hand-off), the List Recorder, the two
legacy tools, and the case-sensitive storage behavior of the same rules. They
use disposable temporary fixtures and fake media/recycle/process boundaries
only; no real archive or live phone is touched.

The staged phone checks live in tests/test_termux_exact_names.py and run
through the Termux entry point on this Windows machine. On-device Termux
verification is a separate pending check.
"""

import datetime
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import daily_cleanup
import main
import move_old_recordings
import record_streams
from core import day_folders
from core import recorder
from core.cleanup_engine import EXIT_COMPLETE, EXIT_STOPPED
from core.streams_config import load_streams_settings
from test_cleanup_engine import (
    FakeClock,
    FakeRecordingTool,
    Settings,
    note_lines,
    ready_index_check,
    summary_payloads,
    write_clip,
)
from test_legacy_resume_and_partial import (
    MoveAnchorThenInterrupt,
    RecordingRenamer,
    _run as run_sorter,
    _state_files,
)
from test_move_old_recordings import quiet_run, write_file


# ---------------------------------------------------------------------------
# Windows Daily Cleanup through the hand entry and the automatic hand-off
# ---------------------------------------------------------------------------


def enable_case_sensitive(path):
    """Ask Windows to treat *path*'s child names case-sensitively."""
    if os.name != "nt":
        return True
    completed = subprocess.run(
        ["fsutil", "file", "setCaseSensitiveInfo", str(path), "enable"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return completed.returncode == 0


def _bin_writer(bin_folder):
    def recycle(path: str) -> None:
        shutil.move(path, os.path.join(str(bin_folder), os.path.basename(path)))

    return recycle


def bin_names(bin_folder):
    return sorted(path.name for path in Path(bin_folder).iterdir())


def _patch_cleanup_engine(tool, bin_folder, clock, monkeypatch):
    monkeypatch.setenv("STREAMS_DISK_WARN_GB", "0.002")
    monkeypatch.setenv("STREAMS_DISK_STOP_GB", "0.001")
    monkeypatch.setenv("CLEANUP_GATE", "off")
    monkeypatch.setattr(daily_cleanup, "configure_logging", lambda *a, **k: None)
    current = daily_cleanup.DayCleanup
    if getattr(current, "_exact_acceptance_wrapper", False):
        return
    original = current

    def build(*args, **kwargs):
        kwargs.setdefault("runner", tool)
        kwargs.setdefault("rebuild_runner", tool)
        kwargs.setdefault("shape_reader", tool.shape)
        kwargs.setdefault("capability_probe", lambda: Settings())
        kwargs.setdefault("index_check", ready_index_check)
        kwargs.setdefault("recycle", _bin_writer(bin_folder))
        kwargs.setdefault("recycle_probe", lambda: None)
        kwargs.setdefault("free_space_bytes", lambda folder: 10 ** 13)
        kwargs.setdefault("clock", clock.monotonic)
        kwargs.setdefault("sleep", clock.sleep)
        kwargs.setdefault("growth_check_seconds", 0.0)
        return original(*args, **kwargs)

    build._exact_acceptance_wrapper = True
    monkeypatch.setattr(daily_cleanup, "DayCleanup", build)


class _FinishedChild:
    def poll(self):
        return 0


def _run_windows_cleanup(
    mode, day_folder, tool, bin_folder, clock, monkeypatch
):
    """Run the shared cleanup through the hand or automatic entry path."""
    _patch_cleanup_engine(tool, bin_folder, clock, monkeypatch)
    day_folder = Path(day_folder)
    if mode == "manual":
        return daily_cleanup.main([str(day_folder)])

    codes = []
    launched = []

    def spawn(day, program_path=None, interpreter=None):
        launched.append(day)
        codes.append(daily_cleanup.main([day]))
        return _FinishedChild()

    day_name = day_folder.name
    if "-" in day_name:
        folder_prefix = day_name.rsplit("-", 1)[0]
    else:
        folder_prefix = ""
    config = SimpleNamespace(
        recording_mode="long-living",
        cleanup_time=datetime.time(4, 0),
        recordings_dir=str(day_folder.parent),
        folder_prefix=folder_prefix,
    )
    monkeypatch.setattr(main, "config", config)
    monkeypatch.setattr(main, "launch_cleanup_process", spawn)
    monkeypatch.setattr(main, "_cleanup_trigger", None)
    monkeypatch.setattr(main, "_cleanup_child", None)
    day = day_folders.recording_day_from_folder_name(day_name)
    assert day is not None
    before = datetime.datetime.combine(
        day + datetime.timedelta(days=1), datetime.time(3, 59)
    )
    after = before.replace(hour=4, minute=0)
    main.hand_off_finished_day(before, None)
    main.hand_off_finished_day(after, None)
    assert launched == [str(day_folder)]
    assert len(codes) == 1
    return codes[0]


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


def write_note(day_folder, *lines):
    (Path(day_folder) / "cleanup-day.txt").write_text(
        "".join(line + "\n" for line in lines), encoding="utf-8"
    )


def note_kinds(day_folder, kind):
    return [line for line in note_lines(day_folder) if line.startswith(kind)]


@pytest.mark.parametrize("mode", ["manual", "automatic"])
class TestWindowsCleanupExactNamesThroughEntryPoints:
    def test_december10_uppercase_file_does_not_finish_lowercase_person(
        self, mode, tmp_path, tool, bin_folder, clock, monkeypatch
    ):
        day_folder = tmp_path / "Clips-20261210"
        day_folder.mkdir()
        old = write_clip(
            day_folder,
            "Adam_20261210_001010.mp4",
            tool,
            content=b"old uppercase bytes",
        )
        person = day_folder / "adam"
        person.mkdir()
        clip = write_clip(person, "adam_20261210_180543.mp4", tool)
        write_note(
            day_folder,
            "FIXED     Adam_20261210_001010.mp4  single-clip, 10.0 seconds",
            "SKIPPED   adam/adam_20261210_180543.mp4  left where it is, "
            "because her day file is already at the top of the day folder",
            "COMPLETE  2026-12-11T04:00:00",
        )

        code = _run_windows_cleanup(
            mode, day_folder, tool, bin_folder, clock, monkeypatch
        )

        assert code == EXIT_COMPLETE
        assert old.read_bytes() == b"old uppercase bytes"
        assert (day_folder / "adam_20261210_180543.mp4").is_file()
        assert bin_names(bin_folder) == ["adam", clip.name]
        assert any(
            line.startswith("FIXED") and "adam_20261210_180543.mp4" in line
            for line in note_lines(day_folder)
        )
        assert "Adam_20261210_001010.mp4" in "\n".join(
            note_kinds(day_folder, "FIXED")
        )

    def test_unrecorded_wrong_case_final_does_not_block_exact_cohort(
        self, mode, tmp_path, tool, bin_folder, clock, monkeypatch
    ):
        day_folder = tmp_path / "Clips-20260105"
        day_folder.mkdir()
        stray = write_clip(
            day_folder,
            "alice_20260105_010204.mp4",
            tool,
            content=b"stray lowercase bytes",
        )
        person = day_folder / "Alice"
        person.mkdir()
        clip = write_clip(person, "Alice_260105_010203.mp4", tool)

        code = _run_windows_cleanup(
            mode, day_folder, tool, bin_folder, clock, monkeypatch
        )

        assert code == EXIT_COMPLETE
        assert (day_folder / "Alice_20260105_010203.mp4").is_file()
        assert stray.read_bytes() == b"stray lowercase bytes"
        assert bin_names(bin_folder) == sorted(["Alice", clip.name])
        note = "\n".join(note_lines(day_folder))
        assert "FIXED     Alice_20260105_010203.mp4" in note
        assert "FIXED     alice_20260105_010204.mp4" not in note

    def test_occupied_case_alias_keeps_both_entry_and_originals(
        self, mode, tmp_path, tool, bin_folder, clock, monkeypatch
    ):
        day_folder = tmp_path / "Clips-20260105"
        day_folder.mkdir()
        occupied = write_clip(
            day_folder,
            "Alice_20260105_010203.mp4",
            tool,
            content=b"existing alias bytes",
        )
        person = day_folder / "alice"
        person.mkdir()
        source = write_clip(person, "alice_260105_010203.mp4", tool)

        code = _run_windows_cleanup(
            mode, day_folder, tool, bin_folder, clock, monkeypatch
        )

        assert code == EXIT_STOPPED
        assert occupied.read_bytes() == b"existing alias bytes"
        assert source.read_bytes() == b"clip bytes"
        assert bin_names(bin_folder) == []
        assert "alice_20260105_010203.mp4" in "\n".join(
            note_lines(day_folder)
        )
        assert note_kinds(day_folder, "FIXED") == []

    def test_mixed_prefixes_in_one_folder_become_separate_exact_groups(
        self, mode, tmp_path, tool, bin_folder, clock, monkeypatch
    ):
        day_folder = tmp_path / "Clips-20260105"
        day_folder.mkdir()
        person = day_folder / "Alice"
        person.mkdir()
        matching = write_clip(person, "Alice_260105_230000.mp4", tool)
        wrong_case = write_clip(person, "alice_260105_233000.mp4", tool)
        other = write_clip(person, "Bob_260105_234000.mp4", tool)

        code = _run_windows_cleanup(
            mode, day_folder, tool, bin_folder, clock, monkeypatch
        )

        assert code == EXIT_COMPLETE
        assert (day_folder / "Alice_20260105_230000.mp4").is_file()
        assert (day_folder / "alice_20260105_233000.mp4").is_file()
        assert (day_folder / "Bob_20260105_234000.mp4").is_file()
        assert not matching.exists()
        assert not wrong_case.exists()
        assert not other.exists()
        assert not person.exists()
        assert bin_names(bin_folder) == sorted(
            ["Alice", matching.name, wrong_case.name, other.name]
        )
        note = "\n".join(note_lines(day_folder))
        assert "FIXED     Alice_20260105_230000.mp4" in note
        assert "FIXED     alice_20260105_233000.mp4" in note
        assert "FIXED     Bob_20260105_234000.mp4" in note

    def test_two_exact_owners_finish_separately_on_case_sensitive_day_folder(
        self, mode, tmp_path, tool, clock, monkeypatch
    ):
        day_folder = tmp_path / "Clips-20260105"
        day_folder.mkdir()
        if not enable_case_sensitive(day_folder):
            pytest.skip("Windows case-sensitive folders are not available here")
        bin_folder = tmp_path / "recycle-bin"
        bin_folder.mkdir()
        if not enable_case_sensitive(bin_folder):
            pytest.skip("Windows case-sensitive folders are not available here")
        (day_folder / "Alice").mkdir()
        (day_folder / "alice").mkdir()
        upper = write_clip(
            day_folder / "Alice",
            "Alice_20260105_010203.mp4",
            tool,
            frames=300,
            seconds=10.0,
        )
        lower = write_clip(
            day_folder / "alice",
            "alice_20260105_010304.mp4",
            tool,
            frames=150,
            seconds=5.0,
        )

        code = _run_windows_cleanup(
            mode, day_folder, tool, bin_folder, clock, monkeypatch
        )

        assert code == EXIT_COMPLETE
        assert (day_folder / "Alice_20260105_010203.mp4").is_file()
        assert (day_folder / "alice_20260105_010304.mp4").is_file()
        assert not upper.exists()
        assert not lower.exists()
        assert bin_names(bin_folder) == sorted(
            ["Alice", "alice", upper.name, lower.name]
        )
        note = "\n".join(note_lines(day_folder))
        assert "FIXED     Alice_20260105_010203.mp4" in note
        assert "FIXED     alice_20260105_010304.mp4" in note
        assert "people=2" in summary_payloads(day_folder)[-1]


def test_exact_completion_repeat_and_automatic_rerun_do_not_duplicate(
    tmp_path, tool, bin_folder, clock, monkeypatch
):
    day_folder = tmp_path / "Clips-20260105"
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    clip = write_clip(person, "Alif_260105_231500.mp4", tool)

    first = _run_windows_cleanup(
        "manual", day_folder, tool, bin_folder, clock, monkeypatch
    )
    assert first == EXIT_COMPLETE
    final = day_folder / "Alif_20260105_231500.mp4"
    final_bytes = final.read_bytes()
    bin_before = bin_names(bin_folder)
    assert bin_before == sorted(["Alif", clip.name])

    second = _run_windows_cleanup(
        "manual", day_folder, tool, bin_folder, clock, monkeypatch
    )
    assert second == EXIT_COMPLETE
    assert final.read_bytes() == final_bytes
    assert bin_names(bin_folder) == bin_before
    assert len(note_kinds(day_folder, "FIXED")) == 1

    automatic = _run_windows_cleanup(
        "automatic", day_folder, tool, bin_folder, clock, monkeypatch
    )
    assert automatic == EXIT_COMPLETE
    assert final.read_bytes() == final_bytes
    assert bin_names(bin_folder) == bin_before
    assert len(note_kinds(day_folder, "FIXED")) == 1
    assert "complete=yes" in summary_payloads(day_folder)[-1]


# ---------------------------------------------------------------------------
# List Recorder: Stream List reply -> real claim book -> real recorder
# ---------------------------------------------------------------------------


class _RecorderChild:
    def __init__(self):
        self.stdin = None
        self.stderr = None
        self.alive = True

    def poll(self):
        return None if self.alive else 0

    def wait(self, timeout=None):
        self.alive = False
        return 0


def test_stream_list_repeat_and_case_variants_record_independently_on_sensitive_storage(
    tmp_path, monkeypatch
):
    day_folder = tmp_path / "20240101"
    day_folder.mkdir()
    if not enable_case_sensitive(day_folder):
        pytest.skip("Windows case-sensitive folders are not available here")
    spawned = []

    def fake_popen(command, **kwargs):
        spawned.append(command)
        return _RecorderChild()

    monkeypatch.setattr(recorder, "choose_live_start_index", lambda url: -3)
    monkeypatch.setattr(recorder, "create_child_job", lambda: None)
    monkeypatch.setattr(recorder, "_children_job", recorder._ChildrenJobForRun())
    monkeypatch.setattr(recorder.subprocess, "Popen", fake_popen)
    reply = json.dumps(
        [
            {"username": "Qiqi", "stream": "http://bridge.test/first.m3u8"},
            {"username": "qiqi", "stream": "http://bridge.test/second.m3u8"},
            {"username": "Qiqi", "stream": "http://bridge.test/repeat.m3u8"},
        ]
    )
    monkeypatch.setattr(
        record_streams, "fetch_stream_list_text", lambda address, timeout: reply
    )
    settings = load_streams_settings(
        {
            "RECORDINGS_DIR": str(tmp_path),
            "STREAMS_DISK_WARN_GB": "10",
            "STREAMS_DISK_STOP_GB": "2",
        }
    )
    farm = record_streams.ListRecorderFarm(
        settings,
        recorder_factory=recorder.Recorder,
        free_space_bytes=lambda folder: 50 * 1024 ** 3,
        recording_day_rule=lambda moment: moment.date(),
    )
    moment = datetime.datetime(2024, 1, 1, 0, 0, 0)
    entries = record_streams.read_list_entries("http://bridge.test/", 5.0)

    farm.cycle(moment, entries)

    assert [entry.username for entry in entries] == ["Qiqi", "qiqi"]
    assert len(spawned) == 2
    joined = " ".join(" ".join(command) for command in spawned)
    assert "Qiqi_" in joined
    assert "qiqi_" in joined
    assert "first.m3u8" in joined
    assert "second.m3u8" in joined
    assert "repeat.m3u8" not in joined
    assert sorted(os.listdir(day_folder)) == ["Qiqi", "qiqi"]
    assert not os.path.samefile(day_folder / "Qiqi", day_folder / "qiqi")
    farm.stop_all()


# ---------------------------------------------------------------------------
# Legacy appearance sorter: interruption and retry with exact case variants
# ---------------------------------------------------------------------------


def _empty_file(root, *relative_names):
    for relative in relative_names:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")


def test_legacy_sorter_interrupted_overnight_case_variants_resume_same_days(
    tmp_path,
):
    archive = tmp_path / "archive"
    _empty_file(
        archive,
        "Alice_240601_235000.mp4",
        "Alice_240602_003000.mp4",
        "alice_240602_120000.mp4",
    )
    anchor_source = archive / "Alice_240601_235000.mp4"
    anchor_dest = (
        archive
        / "Recordings-20240601"
        / "Alice"
        / "Alice_240601_235000.mp4"
    )
    pending_alice_source = archive / "Alice_240602_003000.mp4"
    pending_alice_dest = (
        archive
        / "Recordings-20240601"
        / "Alice"
        / "Alice_240602_003000.mp4"
    )
    lower_source = archive / "alice_240602_120000.mp4"
    lower_dest = (
        archive
        / "Recordings-20240602"
        / "alice"
        / "alice_240602_120000.mp4"
    )
    renamer = MoveAnchorThenInterrupt(archive, anchor_source, anchor_dest)

    code, out, err = run_sorter(
        [str(archive)], stdin_text="MOVE\n", renamer=renamer
    )
    assert code == 1, out + err
    assert anchor_dest.exists() and not anchor_source.exists()
    assert pending_alice_source.exists()
    assert lower_source.exists()
    assert len(_state_files(archive)) == 1

    code, preview, err = run_sorter(
        ["--preview", "--show-files", str(archive)], interactive=False
    )
    assert code == 0, preview + err
    alice_line = next(
        line for line in preview.splitlines() if str(pending_alice_source) in line
    )
    assert str(pending_alice_dest) in alice_line
    assert "Recordings-20240602" not in preview.split(str(lower_source))[0]
    lower_line = next(
        line for line in preview.splitlines() if str(lower_source) in line
    )
    assert str(lower_dest) in lower_line
    assert "Move these 2 clips?" not in preview

    code, cancel_out, err = run_sorter([str(archive)], stdin_text="no\n")
    assert code == 0, cancel_out + err
    assert "Cancelled" in cancel_out
    assert pending_alice_source.exists() and lower_source.exists()

    code, retry_out, err = run_sorter(
        [str(archive)], stdin_text="MOVE\n", renamer=RecordingRenamer()
    )
    assert code == 0, retry_out + err
    assert "Move these 2 clips?" in retry_out
    assert anchor_dest.exists()
    assert pending_alice_dest.exists()
    assert lower_dest.exists()
    assert not pending_alice_source.exists()
    assert not lower_source.exists()
    assert "Alice" not in os.listdir(archive / "Recordings-20240602")
    assert "alice" in os.listdir(archive / "Recordings-20240602")
    assert _state_files(archive) == []


# ---------------------------------------------------------------------------
# Older mover: missing operation record never authorizes source removal
# ---------------------------------------------------------------------------


def test_old_mover_missing_record_after_interruption_keeps_source(
    tmp_path, monkeypatch
):
    old = tmp_path / "old"
    source = write_file(old / "20240101_120000.mp4", b"payload")
    target = old / "Clips-20240101" / "20240101_120000.mp4"
    real_remove = os.remove
    real_rename = os.rename
    state = {"crash": True, "rename_count": 0}

    def cross_disk_then_copy(from_path, to_path):
        if (
            state["rename_count"] == 0
            and os.path.abspath(from_path) == os.path.abspath(str(source))
            and os.path.abspath(to_path) == os.path.abspath(str(target))
        ):
            state["rename_count"] = 1
            raise OSError("simulated a different disk")
        return real_rename(from_path, to_path)

    def crash_on_source_remove(path):
        if state["crash"] and os.path.abspath(path) == os.path.abspath(str(source)):
            state["crash"] = False
            raise SystemExit("simulated crash before source removal")
        return real_remove(path)

    monkeypatch.setattr(os, "rename", cross_disk_then_copy)
    monkeypatch.setattr(os, "remove", crash_on_source_remove)
    with pytest.raises(SystemExit):
        quiet_run(old)

    assert target.read_bytes() == b"payload"
    assert source.is_file()
    records = list((old / move_old_recordings.STATE_DIRNAME).glob("*.json"))
    assert len(records) == 1
    records[0].unlink()

    monkeypatch.setattr(os, "remove", real_remove)
    second = quiet_run(old)

    assert target.read_bytes() == b"payload"
    assert source.read_bytes() == b"payload"
    assert second.moved == []
    assert any(name == "20240101_120000.mp4" for name, _ in second.left)
