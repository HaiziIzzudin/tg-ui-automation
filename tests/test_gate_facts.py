"""Tests for the two fresh facts the Processing Gate asks for.

Every process table is a plain fake and every Schedule file lives in a
temporary folder, so no real process or shared file is touched.
"""

import datetime
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import clip_normalizer
from core import gate_facts
from core import recorder
from core.gate_facts import DEFAULT_SCHEDULE_PATH, ScheduleFacts, count_recordings
from core.recorder import RecorderSettings, build_ffmpeg_command


# 2024-01-01 is a Monday.
_MONDAY = datetime.datetime(2024, 1, 1)


def at(day: datetime.date, hour: int, minute: int = 0, second: int = 0):
    return datetime.datetime(day.year, day.month, day.day, hour, minute, second)


class FakeProcess:
    def __init__(self, cmdline, name="ffmpeg.exe"):
        self.info = {"name": name, "cmdline": cmdline}


class UndescribableProcess:
    def __init__(self, error):
        self._error = error

    @property
    def info(self):
        raise self._error


def fake_table(*processes):
    calls = []

    def process_iter(fields):
        calls.append(list(fields))
        return list(processes)

    process_iter.calls = calls
    return process_iter


def recording_command(url="https://stream.example/live", output=None):
    return [
        "ffmpeg.exe",
        "-hide_banner",
        "-nostats",
        "-i",
        url,
        "-c",
        "copy",
        "-f",
        "segment",
        "-segment_time",
        "60",
        "-strftime",
        "1",
        output or r"C:\Recordings\%Y%m%d_%H%M%S.mp4",
    ]


# ---------------------------------------------------------------------------
# The count
# ---------------------------------------------------------------------------


def test_default_schedule_path_sits_next_to_this_program():
    assert DEFAULT_SCHEDULE_PATH == str(
        Path(__file__).resolve().parent.parent / "schedule.json"
    )


def test_nothing_recording_counts_zero():
    table = fake_table(
        FakeProcess(["python.exe", "main.py"], name="python.exe"),
        FakeProcess(["ffmpeg.exe", "-i", "C:\\Clips\\a.mp4", "C:\\out.mp4"]),
    )

    assert count_recordings(table) == 0
    assert table.calls == [["name", "cmdline"]]


def test_empty_process_table_counts_zero():
    assert count_recordings(fake_table()) == 0


def test_several_recordings_of_both_kinds_are_counted():
    screen_settings = RecorderSettings(
        stream_url="https://stream.example/screen",
        output_dir=r"C:\Recordings",
        clip_seconds=60,
        reconnect_seconds=5.0,
        ffmpeg_path="ffmpeg.exe",
    )
    screen_command = build_ffmpeg_command(
        screen_settings, output_dir=r"C:\Recordings\Day Folder"
    )

    person_settings = RecorderSettings(
        stream_url="rtmp://stream.example/alice",
        output_dir=r"C:\Recordings",
        clip_seconds=60,
        reconnect_seconds=5.0,
        ffmpeg_path="ffmpeg.exe",
        person_name="Alice",
        clip_name_prefix="Alice_",
    )
    person_command = build_ffmpeg_command(
        person_settings,
        output_dir=r"C:\Recordings\Day Folder\Alice",
        recording_day=datetime.date(2026, 12, 15),
    )

    table = fake_table(
        FakeProcess(screen_command),
        FakeProcess(person_command),
        FakeProcess(recording_command("rtsp://stream.example/bob")),
        FakeProcess(recording_command("http://stream.example/carol")),
        FakeProcess(["notepad.exe"], name="notepad.exe"),
    )

    assert count_recordings(table) == 4


@pytest.mark.parametrize(
    "url",
    [
        "http://stream.example/live",
        "https://stream.example/live",
        "rtmp://stream.example/live",
        "rtsp://stream.example/live",
    ],
)
def test_each_live_stream_kind_is_counted(url):
    assert count_recordings(fake_table(FakeProcess(recording_command(url)))) == 1


def test_cleanup_children_are_never_counted():
    piece_cut = clip_normalizer.build_piece_cut_command(
        "ffmpeg.exe",
        r"C:\Clips\Day\Clip.mp4",
        r"C:\Clips\Day\_piece_%03d.mp4",
    )
    cleanup_probe = [
        "ffmpeg.exe",
        "-hide_banner",
        "-i",
        r"C:\Clips\Day\Clip.mp4",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        r"C:\Clips\Day\finished.mp4",
    ]
    table = fake_table(
        FakeProcess(piece_cut),
        FakeProcess(cleanup_probe),
        FakeProcess(
            [
                "ffmpeg.exe",
                "-i",
                r"C:\Clips\Day\Clip.mp4",
                "-f",
                "segment",
                "-strftime",
                "1",
                r"C:\Clips\Day\out_%Y%m%d.mp4",
            ]
        ),
    )

    assert count_recordings(table) == 0


@pytest.mark.parametrize(
    "command",
    [
        ["ffmpeg.exe", "-f", "segment", "-i", "https://x", "-strftime", "1"],
        recording_command(output=r"C:\Recordings\plain.mp4"),
        recording_command(output="%Y%m%d_%H%M%S.mp4"),
        recording_command(output=123),
        ["ffmpeg.exe", "-i", "https://x", "-f", "segment"],
    ],
)
def test_other_command_shapes_are_not_counted(command):
    assert count_recordings(fake_table(FakeProcess(command))) == 0


def test_cmdline_none_is_skipped():
    table = fake_table(
        SimpleNamespace(info={"name": "ffmpeg.exe", "cmdline": None}),
        FakeProcess(recording_command()),
    )

    assert count_recordings(table) == 1


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(lambda: __import__("psutil").NoSuchProcess(123), id="gone"),
        pytest.param(lambda: __import__("psutil").AccessDenied(123), id="denied"),
        pytest.param(lambda: __import__("psutil").ZombieProcess(123), id="zombie"),
        pytest.param(
            lambda: __import__("psutil").TimeoutExpired(123, 1.0), id="timeout"
        ),
    ],
)
def test_an_undescribable_process_is_skipped_without_failing(error):
    table = fake_table(
        UndescribableProcess(error()),
        FakeProcess(recording_command()),
    )

    assert count_recordings(table) == 1


def test_outer_scan_failure_reads_as_cannot_read():
    def broken(fields):
        raise OSError("the process table is gone")

    assert count_recordings(broken) is None


def test_outer_scan_failure_while_iterating_reads_as_cannot_read():
    def broken(fields):
        yield FakeProcess(recording_command())
        raise OSError("the process table died mid-scan")

    assert count_recordings(broken) is None


def test_psutil_is_the_default_table(monkeypatch):
    seen = []

    def fake_process_iter(fields):
        seen.append(list(fields))
        return [FakeProcess(recording_command())]

    monkeypatch.setattr(gate_facts.psutil, "process_iter", fake_process_iter)

    assert count_recordings() == 1
    assert seen == [["name", "cmdline"]]


def test_default_psutil_failure_reads_as_cannot_read(monkeypatch):
    def broken(fields):
        raise RuntimeError("cannot list processes")

    monkeypatch.setattr(gate_facts.psutil, "process_iter", broken)

    assert count_recordings() is None


# ---------------------------------------------------------------------------
# The Schedule answer
# ---------------------------------------------------------------------------


def write_schedule(path, text):
    path.write_text(text, encoding="utf-8")


def test_inside_and_outside_a_plain_time_range(tmp_path):
    path = tmp_path / "schedule.json"
    write_schedule(path, '{"mon": ["09:00-17:00"]}')

    def moment(hour, minute=0):
        fixed = at(_MONDAY.date(), hour, minute)
        return ScheduleFacts(path, now=lambda: fixed)

    assert moment(9, 0).inside_allowed_period() is True   # start counts in
    assert moment(12, 0).inside_allowed_period() is True
    assert moment(16, 59).inside_allowed_period() is True
    assert moment(17, 0).inside_allowed_period() is False  # end counts out
    assert moment(8, 59).inside_allowed_period() is False


def test_a_range_crossing_midnight(tmp_path):
    path = tmp_path / "schedule.json"
    write_schedule(path, '{"mon": ["22:00-02:00"]}')
    tuesday = _MONDAY.date() + datetime.timedelta(days=1)

    def answer(day, hour, minute=0):
        fixed = at(day, hour, minute)
        return ScheduleFacts(path, now=lambda: fixed).inside_allowed_period()

    assert answer(_MONDAY.date(), 21, 59) is False
    assert answer(_MONDAY.date(), 22, 0) is True
    assert answer(_MONDAY.date(), 23, 30) is True
    assert answer(tuesday, 1, 30) is True
    assert answer(tuesday, 2, 0) is False


def test_the_file_is_reread_at_every_call(tmp_path):
    path = tmp_path / "schedule.json"
    write_schedule(path, '{"mon": ["09:00-10:00"]}')
    fixed = at(_MONDAY.date(), 12, 0)
    facts = ScheduleFacts(path, now=lambda: fixed)

    assert facts.inside_allowed_period() is False

    write_schedule(path, '{"mon": ["09:00-17:00"]}')
    assert facts.inside_allowed_period() is True


def test_a_broken_edit_keeps_the_last_good_reading(tmp_path):
    path = tmp_path / "schedule.json"
    write_schedule(path, '{"mon": ["09:00-17:00"]}')

    inside = at(_MONDAY.date(), 12, 0)
    facts_inside = ScheduleFacts(path, now=lambda: inside)
    assert facts_inside.inside_allowed_period() is True

    write_schedule(path, '{"mon": ["09:00-17:00"]')  # broken JSON
    assert facts_inside.inside_allowed_period() is True

    write_schedule(path, "")  # empty file
    assert facts_inside.inside_allowed_period() is True

    outside = at(_MONDAY.date(), 18, 0)
    facts_outside = ScheduleFacts(path, now=lambda: outside)
    write_schedule(path, '{"mon": ["09:00-17:00"]}')
    assert facts_outside.inside_allowed_period() is False
    write_schedule(path, "{broken")
    assert facts_outside.inside_allowed_period() is False


def test_a_broken_file_before_any_good_reading_reads_inside(tmp_path):
    path = tmp_path / "schedule.json"
    write_schedule(path, "{broken")
    fixed = at(_MONDAY.date(), 3, 0)

    facts = ScheduleFacts(path, now=lambda: fixed)
    assert facts.inside_allowed_period() is True

    write_schedule(path, '{"mon": ["09:00-17:00"]}')
    assert facts.inside_allowed_period() is False


def test_a_missing_file_reads_always_inside(tmp_path):
    path = tmp_path / "schedule.json"
    fixed = at(_MONDAY.date(), 3, 0)

    facts = ScheduleFacts(path, now=lambda: fixed)
    assert facts.inside_allowed_period() is True


def test_a_deleted_file_after_a_good_reading_reads_inside_again(tmp_path):
    path = tmp_path / "schedule.json"
    write_schedule(path, '{"mon": ["09:00-17:00"]}')
    fixed = at(_MONDAY.date(), 18, 0)
    facts = ScheduleFacts(path, now=lambda: fixed)

    assert facts.inside_allowed_period() is False

    path.unlink()
    assert facts.inside_allowed_period() is True

    write_schedule(path, '{"mon": ["09:00-17:00"]}')
    assert facts.inside_allowed_period() is False


def test_a_non_file_read_oserror_reads_as_cannot_read(tmp_path, monkeypatch):
    path = tmp_path / "schedule.json"

    def denied(_path):
        raise PermissionError("no access")

    monkeypatch.setattr(gate_facts.schedule, "load_schedule", denied)
    facts = ScheduleFacts(path, now=lambda: at(_MONDAY.date(), 12, 0))

    assert facts.inside_allowed_period() is None


def test_unexpected_read_fault_reads_as_cannot_read(tmp_path, monkeypatch):
    path = tmp_path / "schedule.json"

    def broken(_path):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(gate_facts.schedule, "load_schedule", broken)
    facts = ScheduleFacts(path, now=lambda: at(_MONDAY.date(), 12, 0))

    assert facts.inside_allowed_period() is None


def test_a_broken_clock_reads_as_cannot_read(tmp_path):
    path = tmp_path / "schedule.json"
    write_schedule(path, '{"mon": ["09:00-17:00"]}')

    def broken_clock():
        raise RuntimeError("no clock")

    facts = ScheduleFacts(path, now=broken_clock)
    assert facts.inside_allowed_period() is None


def test_the_module_carries_no_logging():
    source = Path(gate_facts.__file__).read_text(encoding="utf-8")
    assert "logging" not in source
    assert "logger" not in source
