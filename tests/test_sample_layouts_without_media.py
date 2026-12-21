"""Filename and discovery checks for the three supplied layout shapes.

These tests use only anonymous temporary folders and empty stand-in ``.mp4``
files. They exercise the naming and folder discovery path only: no media tool
is started, no picture or sound is decoded, and no generated-media sound check
is performed here. Passing these checks therefore does **not** prove that the
historical recordings can be recovered or that their sound ends are correct;
the generated-media sound tests cover that separately.
"""

import datetime
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import bounded_capture, clip_normalizer, cleanup_engine, day_folders
from core import tool_watchdog
from core.cleanup_engine import DayCleanup

# The Recording Day every accepted name and the Day Folder must carry.
_DECEMBER_10 = datetime.date(2026, 12, 10)
_DAY_FOLDER_PREFIX = "Clips"


def _refuse_media_tool(*args, **kwargs):
    raise AssertionError("a media tool or process boundary was invoked")


def _refuse(*args, **kwargs):
    raise AssertionError("a process boundary was invoked during discovery")


@pytest.fixture
def no_media_tools(monkeypatch):
    """Make every process and media boundary fail if discovery calls it."""
    for name in ("Popen", "run", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, _refuse_media_tool)
    monkeypatch.setattr(os, "system", _refuse_media_tool)
    monkeypatch.setattr(os, "popen", _refuse_media_tool)
    monkeypatch.setattr(
        cleanup_engine, "run_bounded_cleanup_command", _refuse_media_tool
    )
    monkeypatch.setattr(bounded_capture, "_start_process", _refuse_media_tool)
    monkeypatch.setattr(clip_normalizer.subprocess, "run", _refuse_media_tool)
    monkeypatch.setattr(tool_watchdog, "_start_process", _refuse_media_tool)


def _empty_clip(folder: Path, name: str) -> Path:
    """Create one empty stand-in MP4 file and return its path."""
    path = folder / name
    path.write_bytes(b"")
    return path


def _build_layout_day_folder(tmp_path: Path) -> Path:
    """Create the Day Folder shape with three Person Folders.

    Two Person Folders hold one accepted Clip each; the third holds two
    accepted Clips. Creation order in the two-Clip folder is deliberately the
    reverse of their start times so start-order sorting is observable.
    """
    day_folder = Path(
        day_folders.day_folder_path(
            str(tmp_path), _DAY_FOLDER_PREFIX, _DECEMBER_10
        )
    )
    day_folder.mkdir(parents=True)

    alpha = Path(
        day_folders.person_folder_path(str(day_folder), "Alpha")
    )
    bravo = Path(
        day_folders.person_folder_path(str(day_folder), "Bravo")
    )
    charlie = Path(
        day_folders.person_folder_path(str(day_folder), "Charlie")
    )
    for folder in (alpha, bravo, charlie):
        folder.mkdir()

    _empty_clip(alpha, "Alpha_20261210_080000.mp4")
    _empty_clip(bravo, "Bravo_20261210_093000.mp4")
    # Later Clip written first: discovery must still return them start-ordered.
    _empty_clip(charlie, "Charlie_20261210_180000.mp4")
    _empty_clip(charlie, "Charlie_20261210_091500.mp4")
    return day_folder


def _engine_for(day_folder: Path) -> DayCleanup:
    """Build the cleanup engine with every media boundary replaced by a refusal.

    Construction itself does not run any tool; the callables exist so a stray
    call along the naming/discovery path fails immediately.
    """
    return DayCleanup(
        str(day_folder),
        runner=_refuse_media_tool,
        rebuild_runner=_refuse_media_tool,
        watch_runner=_refuse_media_tool,
        shape_reader=_refuse_media_tool,
        sound_reader=_refuse_media_tool,
        encoder_chooser=_refuse_media_tool,
        capability_probe=_refuse_media_tool,
        index_check=_refuse_media_tool,
        recycle=_refuse_media_tool,
        recycle_probe=_refuse_media_tool,
        free_space_bytes=_refuse_media_tool,
        clock=_refuse_media_tool,
        wall_clock=_refuse_media_tool,
        sleep=_refuse_media_tool,
    )


def test_three_sample_layout_shapes_discover_four_exact_december10_clips(
    tmp_path, no_media_tools
):
    """Three anonymous Person Folders yield four exact, start-ordered Clips.

    This checks names, folder spelling, the carried Recording Day and order
    only. It uses empty stand-ins and never opens media, so it is not a
    generated-media sound test and not proof of historical recovery.
    """
    day_folder = _build_layout_day_folder(tmp_path)
    layout = _engine_for(day_folder)._discover()

    assert layout.day == _DECEMBER_10
    assert layout.people == ("Alpha", "Bravo", "Charlie")
    assert layout.strays == ()
    assert layout.screen_clips == ()
    assert layout.unrecorded_day_files == ()

    expected = {
        "Alpha": ["Alpha_20261210_080000.mp4"],
        "Bravo": ["Bravo_20261210_093000.mp4"],
        "Charlie": [
            "Charlie_20261210_091500.mp4",
            "Charlie_20261210_180000.mp4",
        ],
    }
    for person, names in expected.items():
        clips = layout.clips[person]
        assert [os.path.basename(clip.path) for clip in clips] == names
        for clip in clips:
            assert clip.name.person == person
            assert clip.name.date == _DECEMBER_10
            assert Path(clip.path).read_bytes() == b""

    recognized = [
        clip
        for person in layout.people
        for clip in layout.clips[person]
    ]
    assert len(recognized) == 4
    assert layout.mismatched == ()


def test_mismatched_case_clip_is_held_and_not_counted_recognized(
    tmp_path, no_media_tools
):
    """A case-only wrong-spelling Clip is held apart without blocking the rest.

    The refusal control lives beside a correctly named Clip in the same Person
    Folder. Discovery must still recognize all four accepted Clips (including
    the one beside the refusal), list the refusal as mismatched, keep its bytes
    untouched and not count it as another recognized Clip or person. This uses
    empty stand-ins only; it is not a sound test or historical recovery proof.
    """
    day_folder = _build_layout_day_folder(tmp_path)
    alpha_folder = Path(
        day_folders.person_folder_path(str(day_folder), "Alpha")
    )
    refusal = _empty_clip(
        alpha_folder, "alpha_20261210_081500.mp4"
    )

    layout = _engine_for(day_folder)._discover()

    assert layout.day == _DECEMBER_10
    assert layout.people == ("Alpha", "Bravo", "Charlie")
    # The refusal is held in the mismatch bucket, not a recognized Clip.
    assert len(layout.mismatched) == 1
    assert os.path.samefile(layout.mismatched[0], refusal)
    assert [
        os.path.basename(clip.path) for clip in layout.clips["Alpha"]
    ] == ["Alpha_20261210_080000.mp4"]
    recognized_paths = [
        clip.path
        for person in layout.people
        for clip in layout.clips[person]
    ]
    assert len(recognized_paths) == 4
    assert all(not os.path.samefile(path, refusal) for path in recognized_paths)
    # Its case-only person spelling is not added as a fourth recognized person.
    assert layout.person_names == ("Alpha", "Bravo", "Charlie")
    # Held means the stand-in file is still where it was with its bytes intact.
    assert refusal.is_file()
    assert refusal.read_bytes() == b""
