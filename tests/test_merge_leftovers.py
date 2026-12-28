"""Manual --merge-leftovers recovery for leftover Clips beside a finished day."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import daily_cleanup
from core.cleanup_engine import EXIT_COMPLETE
from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    write_clip,
)

FIXED_LINE = "FIXED"
MERGED_LINE = "MERGED"
RECYCLED_LINE = "RECYCLED"
DAY_FILE_NAME = "Alif_20260105_231500.mp4"
EARLY_CLIP_NAME = "Alif_260105_230000.mp4"
LATE_CLIP_NAME = "Alif_260105_233000.mp4"


@pytest.fixture(autouse=True)
def enrolled_recording_root(tmp_path):
    from test_cleanup_engine import enroll_recording_root_for

    enroll_recording_root_for(tmp_path / DAY_FOLDER_NAME)
    yield


@pytest.fixture
def day_folder(tmp_path):
    folder = tmp_path / DAY_FOLDER_NAME
    folder.mkdir()
    return folder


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


def put_recorded_day_file(
    day_folder,
    tool,
    *,
    name=DAY_FILE_NAME,
    frames=300,
    seconds=10.0,
    kind=FIXED_LINE,
    detail="single-clip, 10.0 seconds",
):
    path = Path(day_folder) / name
    path.write_bytes(b"day file bytes")
    tool.media[str(path)] = (frames, seconds)
    tool.converted[str(path)] = frames
    tool.sound_ends[str(path)] = seconds
    (Path(day_folder) / "cleanup-day.txt").write_text(
        f"{kind:<10}{name}  {detail}\n", encoding="utf-8"
    )
    return path


def note_kinds(day_folder, kind):
    return [line for line in note_lines(day_folder) if line.startswith(kind)]


def bin_names(bin_folder):
    return sorted(path.name for path in Path(bin_folder).iterdir())


def engine(day_folder, tool, bin_folder, clock, **kwargs):
    kwargs.setdefault("merge_leftovers", True)
    return make_engine(day_folder, tool, bin_folder, clock, **kwargs)


def test_default_without_switch_still_leaves_leftovers_alone(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    leftover = write_clip(person, EARLY_CLIP_NAME, tool, frames=150, seconds=5.0)
    day_file = put_recorded_day_file(day_folder, tool)

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert day_file.read_bytes() == b"day file bytes"
    assert leftover.read_bytes() == b"clip bytes"
    assert bin_names(bin_folder) == []


def test_earlier_leftover_and_recorded_day_merge_in_filename_order(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    write_clip(person, EARLY_CLIP_NAME, tool, frames=150, seconds=5.0)
    old_day = put_recorded_day_file(day_folder, tool)

    result = engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final = day_folder / "Alif_20260105_230000.mp4"
    assert final.is_file()
    assert not old_day.exists()
    assert not person.exists()
    # The old day file and the leftover Original both went to the bin.
    assert bin_names(bin_folder) == sorted(
        ["Alif", DAY_FILE_NAME, EARLY_CLIP_NAME]
    )
    # The recorded day's own decode plus the leftover decode, in order.
    assert tool.converted_count(str(final)) == 450
    # Copies were made in filename timestamp order: early content first.
    copy_sources = [
        command[command.index("-i") + 1]
        for command in tool.commands
        if "-filter_complex" in command and "-i" in command
    ]
    assert copy_sources[0] == str(person / EARLY_CLIP_NAME)
    assert copy_sources[1] == str(old_day)
    # One done mark only: the old FIXED record was replaced by the merged one.
    assert note_kinds(day_folder, FIXED_LINE) == []
    merged = note_kinds(day_folder, MERGED_LINE)
    assert len(merged) == 1
    assert "Alif_20260105_230000.mp4" in merged[0]


def test_later_leftover_merges_after_the_recorded_day_and_avoids_name_clash(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    write_clip(person, LATE_CLIP_NAME, tool, frames=150, seconds=5.0)
    old_day = put_recorded_day_file(day_folder, tool)

    result = engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final = day_folder / "Alif_20260105_233000.mp4"
    assert final.is_file()
    assert not old_day.exists()
    assert tool.converted_count(str(final)) == 450
    copy_sources = [
        command[command.index("-i") + 1]
        for command in tool.commands
        if "-filter_complex" in command and "-i" in command
    ]
    assert copy_sources[0] == str(old_day)
    assert copy_sources[1] == str(person / LATE_CLIP_NAME)
    assert len(note_kinds(day_folder, MERGED_LINE)) == 1
    assert note_kinds(day_folder, FIXED_LINE) == []


def test_failed_leftover_keeps_recorded_day_intact(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    # A leftover the tool can never read.
    write_clip(person, EARLY_CLIP_NAME)
    old_day = put_recorded_day_file(day_folder, tool)

    result = engine(day_folder, tool, bin_folder, clock).run()

    assert old_day.read_bytes() == b"day file bytes"
    assert bin_names(bin_folder) == []
    assert len(note_kinds(day_folder, FIXED_LINE)) == 1
    assert not (day_folder / "Alif_20260105_230000.mp4").exists()


def test_parser_accepts_merge_leftovers_switch():
    parser = daily_cleanup.build_parser()
    arguments = parser.parse_args(
        ["--merge-leftovers", "D:\\Videos\\Clips-20260105"]
    )
    assert arguments.merge_leftovers is True
    assert parser.parse_args(["D:\\Videos\\Clips-20260105"]).merge_leftovers is False


def test_hand_entry_passes_merge_leftovers_to_the_engine(
    day_folder, tool, bin_folder, clock, monkeypatch
):
    from test_cleanup_engine import Settings, ready_index_check
    from test_exact_name_cleanup import _bin_writer

    person = day_folder / "Alif"
    person.mkdir()
    write_clip(person, EARLY_CLIP_NAME, tool, frames=150, seconds=5.0)
    old_day = put_recorded_day_file(day_folder, tool)
    monkeypatch.setenv("STREAMS_DISK_WARN_GB", "0.002")
    monkeypatch.setenv("STREAMS_DISK_STOP_GB", "0.001")
    monkeypatch.setenv("CLEANUP_GATE", "off")
    monkeypatch.setattr(daily_cleanup, "configure_logging", lambda *a, **k: None)
    original = daily_cleanup.DayCleanup
    seen = {}

    def build(*args, **kwargs):
        seen["merge_leftovers"] = kwargs.get("merge_leftovers")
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

    monkeypatch.setattr(daily_cleanup, "DayCleanup", build)
    code = daily_cleanup.main(["--merge-leftovers", str(day_folder)])

    assert code == EXIT_COMPLETE
    assert seen["merge_leftovers"] is True
    assert (day_folder / "Alif_20260105_230000.mp4").is_file()
    assert not old_day.exists()


def test_hardware_only_allows_merge_leftovers(
    day_folder, tool, clock
):
    from test_parallel_cleanup import make_engine as make_hw_engine, nv_h265

    person = day_folder / "Alif"
    person.mkdir()
    write_clip(person, EARLY_CLIP_NAME, tool, frames=150, seconds=5.0)
    old_day = put_recorded_day_file(day_folder, tool)
    engine_hw = make_hw_engine(day_folder, tool, tool, [nv_h265()])
    engine_hw.merge_leftovers = True

    result = engine_hw.run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final = day_folder / "Alif_20260105_230000.mp4"
    assert final.is_file()
    assert not old_day.exists()
    assert tool.converted_count(str(final)) == 450
    copy_commands = [
        command
        for command in tool.commands
        if "-filter_complex" in command and "-c:v" in command
    ]
    assert copy_commands
    for command in copy_commands:
        assert command[command.index("-c:v") + 1] == "hevc_nvenc"
    assert len(note_kinds(day_folder, MERGED_LINE)) == 1
    assert note_kinds(day_folder, FIXED_LINE) == []
