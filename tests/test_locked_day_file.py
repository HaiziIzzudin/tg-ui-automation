"""Tests for a day file whose move up to the top meets a file held open.

Windows refuses to move a file while another program holds a handle on it. Two
kinds of holding matter:

* a moment of holding - a virus scanner reading the file that was just written,
  an indexer looking at a new name - which must simply be waited out;
* a program that keeps the file all the time - another cleanup run's stuck tool,
  a player left open - which is a machine fault: the person is unfinished, no
  Original is touched, and the run says what to close.

The day file's temporary name also carries a token unique to the run, so a tool
left over from an earlier run cannot be holding *this* run's name open at all.
"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import cleanup_engine
from core.cleanup_engine import (
    TEMP_PREFIX,
    move_into_place,
)

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    write_clip,
)

CLIP_NAME = "Alif_260105_231500.mp4"
DAY_FILE_NAME = "Alif_20260105_231500.mp4"


@pytest.fixture
def day_folder(tmp_path):
    folder = tmp_path / DAY_FOLDER_NAME
    folder.mkdir()
    return folder


@pytest.fixture
def tool():
    return FakeRecordingTool()


@pytest.fixture
def bin_folder(tmp_path):
    folder = tmp_path / "recycle-bin"
    folder.mkdir()
    return folder


@pytest.fixture
def clock():
    return FakeClock()


def busy_replacer(real, when, failures):
    """Return an ``os.replace`` that refuses *failures* times for *when* targets."""
    state = {"left": failures}

    def replace(source, target, *args, **kwargs):
        if when(str(target)) and state["left"] > 0:
            state["left"] -= 1
            raise PermissionError(
                32, "The process cannot access the file because it is being used "
                "by another process", str(source)
            )
        return real(source, target, *args, **kwargs)

    return replace


class TestWaitingForAMomentaryHandle:
    def test_a_free_file_is_moved_on_the_first_ask(self, tmp_path):
        source = tmp_path / "source.mp4"
        target = tmp_path / "target.mp4"
        source.write_bytes(b"day")

        def never(*_args):
            raise AssertionError("a free file must not be waited for")

        assert move_into_place(str(source), str(target), sleep=never) is None
        assert target.read_bytes() == b"day"
        assert not source.exists()

    def test_a_handle_that_lets_go_is_waited_out(self, monkeypatch, tmp_path):
        source = tmp_path / "source.mp4"
        target = tmp_path / "target.mp4"
        source.write_bytes(b"day")
        real = os.replace
        monkeypatch.setattr(
            cleanup_engine.os,
            "replace",
            busy_replacer(real, lambda name: name.endswith("target.mp4"), 2),
        )
        pauses = []

        problem = move_into_place(
            str(source), str(target), attempts=4, pause=0.5, sleep=pauses.append
        )

        assert problem is None
        assert pauses == [0.5, 0.5]
        assert target.read_bytes() == b"day"

    def test_a_handle_that_never_lets_go_ends_with_the_last_error(
        self, monkeypatch, tmp_path
    ):
        source = tmp_path / "source.mp4"
        target = tmp_path / "target.mp4"
        source.write_bytes(b"day")
        real = os.replace
        monkeypatch.setattr(
            cleanup_engine.os,
            "replace",
            busy_replacer(real, lambda name: name.endswith("target.mp4"), 99),
        )
        pauses = []

        problem = move_into_place(
            str(source), str(target), attempts=3, pause=0.5, sleep=pauses.append
        )

        assert isinstance(problem, OSError)
        assert "being used by another process" in str(problem)
        assert pauses == [0.5, 0.5]
        # Nothing was lost: the file is still where the build left it.
        assert source.read_bytes() == b"day"
        assert not target.exists()


class TestTheTemporaryNameBelongsToOneRun:
    def test_two_runs_never_share_a_temporary_name(self, day_folder, tool, bin_folder, clock):
        first = make_engine(day_folder, tool, bin_folder, clock)
        second = make_engine(day_folder, tool, bin_folder, clock)
        folder = str(day_folder / "Alif")
        final_path = str(day_folder / DAY_FILE_NAME)

        first_name = first._day_temporary_path(folder, final_path)
        second_name = second._day_temporary_path(folder, final_path)

        assert first_name != second_name
        for name in (first_name, second_name):
            base = os.path.basename(name)
            assert base.startswith(TEMP_PREFIX)
            assert base.endswith(DAY_FILE_NAME)
            assert name != final_path

    def test_the_name_still_says_which_day_file_is_being_built(
        self, day_folder, tool, bin_folder, clock
    ):
        engine = make_engine(day_folder, tool, bin_folder, clock)
        final_path = str(day_folder / DAY_FILE_NAME)

        name = engine._day_temporary_path(str(day_folder / "Alif"), final_path)

        assert DAY_FILE_NAME in os.path.basename(name)


class TestARealDayMeetsARealLock:
    def test_a_handle_that_never_lets_go_leaves_the_day_open_and_says_what_to_do(
        self, monkeypatch, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alif"
        person.mkdir()
        original = write_clip(person, CLIP_NAME, tool)
        real = os.replace
        final_path = day_folder / DAY_FILE_NAME
        monkeypatch.setattr(
            cleanup_engine.os,
            "replace",
            busy_replacer(
                real, lambda name: name.endswith(os.path.basename(str(final_path))), 99
            ),
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == cleanup_engine.EXIT_STOPPED
        # The day is unfinished, the Original is exactly where it was, and no
        # done mark was written.
        assert original.exists()
        assert not final_path.exists()
        report = "\n".join(result.summary.report_lines())
        assert "Unfinished:" in report
        assert "Close whatever program is holding that file open" in report
