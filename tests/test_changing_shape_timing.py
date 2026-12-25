"""Ticket 01: keep one 30 fps picture clock through in-Clip size changes.

The Windows re-timed writers and the independent converted-count read share one
timing recipe: the picture graph stays alive across a size change, geometry and
pixel format are normalised before the single rate filter, and the clock is
zeroed once after conversion. Sound filtering is isolated from that graph.
"""
import datetime
import os
import shutil
import subprocess
import sys
from fractions import Fraction
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from core import cleanup_engine
from core import clip_normalizer
from core import index_rebuild
from core import termux_day
from core import termux_storage
from core.cleanup_engine import EXIT_COMPLETE, EXIT_STOPPED, TEMP_PREFIX

from sound_correction_helpers import legacy_target_command

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    write_clip,
)

MOMENT = datetime.datetime(2026, 1, 5, 23, 0, 0)


def _ready_index_check():
    return index_rebuild.ToolCheck(
        ready=True,
        found=True,
        path=index_rebuild.default_tool_path(),
        sentence=index_rebuild.READY_SENTENCE,
    )


class _Bin:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.recycled = []

    def __call__(self, path):
        self.recycled.append(path)
        shutil.move(path, str(self.folder / os.path.basename(path)))


def _run_real_day(day_folder, bin_box):
    return cleanup_engine.DayCleanup(
        str(day_folder),
        index_check=_ready_index_check,
        recycle=bin_box,
        recycle_probe=lambda: None,
        growth_check_seconds=0.1,
        wait_poll_seconds=0.1,
        disk_warn_bytes=1024 ** 2,
        disk_stop_bytes=1024,
    ).run()


def _run(command):
    completed = subprocess.run(
        command,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert completed.returncode == 0, completed.stderr
    return completed


def _make_segments_clip(
    path, segments, sound_frequency=440, held_first=None, hold_ticks=2
):
    """Write one Clip whose picture size changes between segments.

    Each segment is ``(width, height, colour, frames, rate)``. The picture-only
    segments are joined with the concat demuxer and stream copied, so the result
    is a real single H.264 stream whose SPS changes mid-file; the sound is added
    afterwards from one continuous tone.

    *held_first* maps a segment index to a marker colour painted on its first
    picture, then holds that picture for *hold_ticks* source frames.
    """
    held_first = dict(held_first or {})
    path = Path(path)
    work = path.parent / (path.stem + "-segments")
    work.mkdir(parents=True, exist_ok=True)
    listed = []
    total_seconds = 0.0
    for index, (width, height, colour, frames, rate) in enumerate(segments):
        segment = work / f"segment-{index}.mp4"
        video_filter = []
        if index in held_first:
            marker = held_first[index]
            video_filter = [
                "-vf",
                f"drawbox=c={marker}:t=fill:enable='eq(n,0)',"
                f"setpts='if(gte(N,1),PTS+{hold_ticks},PTS)'",
            ]
            total_seconds += hold_ticks / rate
        _run([
            "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y",
            "-f", "lavfi",
            "-i", f"color=c={colour}:s={width}x{height}:r={rate}:d={frames / rate + 1}",
            *video_filter,
            "-frames:v", str(frames), "-an",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            str(segment),
        ])
        listed.append(segment)
        total_seconds += frames / rate
    list_file = work / "list.txt"
    list_file.write_text(
        "".join(f"file '{segment.name}'\n" for segment in listed),
        encoding="ascii",
    )
    combined = work / "combined.mp4"
    _run([
        "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y",
        "-f", "concat", "-safe", "0", "-i", str(list_file),
        "-c", "copy", "-fps_mode", "passthrough", str(combined),
    ])
    _run([
        "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y",
        "-i", str(combined),
        "-f", "lavfi", "-i",
        f"sine=frequency={sound_frequency}:sample_rate=48000:duration={total_seconds}",
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "copy", "-c:a", "aac", str(path),
    ])
    return path


def _make_simple_clip(path, width, height, colour, frames, rate=30):
    _run([
        "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y",
        "-f", "lavfi",
        "-i", f"color=c={colour}:s={width}x{height}:r={rate}:d={frames / rate + 1}",
        "-frames:v", str(frames),
        "-an",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        str(path) + ".picture.mp4",
    ])
    _run([
        "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y",
        "-i", str(path) + ".picture.mp4",
        "-f", "lavfi", "-i",
        f"sine=frequency=880:sample_rate=48000:duration={frames / rate}",
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "copy", "-c:a", "aac", str(path),
    ])
    os.remove(str(path) + ".picture.mp4")
    return path


def _frame_rgb(path, indices):
    expression = "+".join(f"eq(n\\,{index})" for index in indices)
    completed = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostdin", "-v", "error",
            "-i", str(path),
            "-vf", f"select='{expression}',scale=1:1",
            "-fps_mode", "passthrough",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ],
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert completed.returncode == 0, completed.stderr.decode(errors="replace")
    data = completed.stdout
    assert len(data) == 3 * len(indices)
    return {
        index: tuple(data[offset:offset + 3])
        for index, offset in zip(indices, range(0, len(data), 3))
    }


def _nearest_colour(actual, palette):
    distances = [
        sum((actual[channel] - rgb[channel]) ** 2 for channel in range(3))
        for _name, rgb in palette
    ]
    nearest = min(range(len(palette)), key=lambda index: distances[index])
    assert distances[nearest] <= 80 ** 2, (actual, distances)
    return palette[nearest][0]


def _picture_packet_times(path):
    completed = _run([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "packet=pts_time,duration_time",
        "-of", "csv=p=0", str(path),
    ])
    rows = []
    for line in completed.stdout.splitlines():
        if not line.strip():
            continue
        pts, duration = line.split(",")[:2]
        rows.append((float(pts), float(duration)))
    rows.sort()
    return rows


def _assert_exact_grid(path, expected_pictures):
    rows = _picture_packet_times(path)
    assert len(rows) == expected_pictures
    assert rows[0][0] == pytest.approx(0.0, abs=1e-6)
    for index, (pts, duration) in enumerate(rows):
        assert pts == pytest.approx(index / 30, abs=1e-4)
        assert duration == pytest.approx(1 / 30, abs=1e-4)
    last_start, last_duration = rows[-1]
    assert last_start + last_duration == pytest.approx(
        expected_pictures / 30, abs=1e-4
    )


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="no recording tool on this machine",
)
def test_retimed_commands_keep_the_graph_alive_normalize_before_fps_and_isolate_sound():
    sound = clip_normalizer.SoundFacts(picture_seconds=5.0, has_usable_sound=True)
    copy = clip_normalizer.build_copy_command(
        "in.mp4", "out.mp4", MOMENT, clip_normalizer.SQUARE,
        encoder=clip_normalizer.CPU_ENCODER, sound=sound,
        continuous_picture_clock=True,
    )
    assert copy[copy.index("-reinit_filter:v:0") + 1] == "0"
    assert copy.index("-reinit_filter:v:0") < copy.index("-i")
    assert copy[copy.index("-fps_mode") + 1] == "passthrough"
    graph = copy[copy.index("-filter_complex") + 1]
    assert graph.startswith("[0:v]")
    assert graph.endswith("[v]")
    chain = graph[len("[0:v]"):-len("[v]")]
    assert chain.index("scale=") < chain.index("format=yuv420p")
    assert chain.index("format=yuv420p") < chain.index("setsar=1")
    assert chain.index("setsar=1") < chain.index("fps=30")
    assert chain.index("fps=30") < chain.index("setpts=PTS-STARTPTS")
    assert chain.count("setpts=") == 1
    assert "[0:a]" not in graph
    assert copy[copy.index("-af") + 1] == clip_normalizer.sound_chain(sound)

    single = clip_normalizer.build_single_clip_command(
        "in.mp4", "out.mp4", MOMENT,
        shape=clip_normalizer.PictureShape(640, 480),
        box=clip_normalizer.LANDSCAPE,
        encoder=clip_normalizer.CPU_ENCODER,
        sound=sound,
        continuous_picture_clock=True,
    )
    assert single[single.index("-reinit_filter:v:0") + 1] == "0"
    assert single[single.index("-fps_mode") + 1] == "passthrough"
    single_graph = single[single.index("-filter_complex") + 1]
    assert "format=yuv420p" in single_graph
    assert "setpts=PTS-STARTPTS" in single_graph
    assert "[0:a]" not in single_graph
    assert single[single.index("-af") + 1] == clip_normalizer.sound_chain(sound)

    count = cleanup_engine.build_converted_count_command(
        "ffmpeg", "in.mp4", continuous_picture_clock=True
    )
    assert count[count.index("-reinit_filter:v:0") + 1] == "0"
    assert count.index("-reinit_filter:v:0") < count.index("-i")
    assert count[count.index("-vf") + 1].endswith(
        "format=yuv420p,setsar=1,fps=30,setpts=PTS-STARTPTS"
    )
    assert count[count.index("-fps_mode") + 1] == "passthrough"

    # Native copies and the old default builders keep their old policies.
    copied = clip_normalizer.build_single_clip_command(
        "in.mp4", "out.mp4", MOMENT,
        shape=clip_normalizer.LANDSCAPE,
        box=clip_normalizer.LANDSCAPE,
    )
    assert "-reinit_filter:v:0" not in copied
    assert "-filter_complex" not in copied
    assert "-fps_mode" not in copied
    old_copy = clip_normalizer.build_copy_command(
        "in.mp4", "out.mp4", MOMENT, clip_normalizer.LANDSCAPE,
        encoder=clip_normalizer.CPU_ENCODER, sound=sound,
    )
    assert "-reinit_filter:v:0" not in old_copy
    assert "-fps_mode" not in old_copy
    old_count = cleanup_engine.build_converted_count_command("ffmpeg", "in.mp4")
    assert old_count[old_count.index("-vf") + 1] == "fps=30"


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="no recording tool on this machine",
)
def test_real_single_clip_size_change_reproduces_loss_then_passes_with_exact_grid(
    tmp_path, monkeypatch,
):
    clip_normalizer.reset_encoder_cache()
    day_folder = tmp_path / "Clips-20260105"
    person = day_folder / "PersonA"
    person.mkdir(parents=True)
    source = person / "PersonA_260105_230000.mp4"
    # 25 fps, 50 red pictures at 320x240 then 33 blue at 200x150. The new
    # size opens with one white marker picture held for two source frames:
    # 3.32 s + 0.08 s = 3.40 s = 102 pictures on the 30 fps grid.
    _make_segments_clip(
        source,
        [
            (320, 240, "red", 50, 25),
            (200, 150, "blue", 33, 25),
        ],
        held_first={1: "white"},
    )
    expected_pictures = 102

    # Old writer route: the 30 fps picture graph resets at the size change and
    # loses changed pictures; the day is refused and the Original is kept.
    real_single = clip_normalizer.build_single_clip_command

    def legacy_single(*args, **kwargs):
        kwargs["continuous_picture_clock"] = False
        return real_single(*args, **kwargs)

    monkeypatch.setattr(clip_normalizer, "build_single_clip_command", legacy_single)
    bin_box = _Bin(tmp_path / "bin-old")
    old_result = _run_real_day(day_folder, bin_box)
    assert old_result.exit_code == cleanup_engine.EXIT_STOPPED
    assert source.is_file()
    assert not (day_folder / "PersonA_20260105_230000.mp4").exists()
    assert "Fixed Copy check refused it" in "\n".join(old_result.summary.unfinished)
    monkeypatch.undo()

    # New Windows route: same generated Clip finishes with every converted
    # picture, exact zero-based 30 fps grid, retained sound and disposition order.
    bin_box = _Bin(tmp_path / "bin-new")
    result = _run_real_day(day_folder, bin_box)
    assert result.exit_code == cleanup_engine.EXIT_COMPLETE, result.reason
    final = day_folder / "PersonA_20260105_230000.mp4"
    assert final.is_file()
    assert not source.exists()
    _assert_exact_grid(final, expected_pictures)

    colours = _frame_rgb(final, [0, 55, 60, 61, 63, 65, 101])
    palette = [
        ("red", (255, 0, 0)),
        ("white", (255, 255, 255)),
        ("blue", (0, 0, 255)),
    ]
    assert _nearest_colour(colours[0], palette) == "red"
    assert _nearest_colour(colours[55], palette) == "red"
    # The size switch is at slot 60; the held white marker occupies the next
    # four grid slots, then the blue picture continues to the last slot.
    assert [_nearest_colour(colours[index], palette) for index in (60, 61, 63)] == [
        "white", "white", "white",
    ]
    assert _nearest_colour(colours[65], palette) == "blue"
    assert _nearest_colour(colours[101], palette) == "blue"
    note_text = (day_folder / "cleanup-day.txt").read_text(encoding="utf-8")
    assert "sound rewritten once" not in note_text

    note = (day_folder / "cleanup-day.txt").read_text(encoding="utf-8")
    lines = note.splitlines()
    fixed_index = next(i for i, line in enumerate(lines) if line.startswith("FIXED"))
    recycled_index = next(
        i for i, line in enumerate(lines) if line.startswith("RECYCLED")
    )
    promoted_index = next(
        i for i, line in enumerate(lines) if line.startswith("PROMOTED")
    )
    complete_index = next(
        i for i, line in enumerate(lines) if line.startswith("COMPLETE")
    )
    assert fixed_index < recycled_index < promoted_index < complete_index


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="no recording tool on this machine",
)
def test_real_fit_and_pad_multi_clip_group_seam_keeps_the_changing_clip(
    tmp_path, monkeypatch,
):
    clip_normalizer.reset_encoder_cache()
    monkeypatch.setattr(cleanup_engine, "MERGE_GROUP_MAX_CLIPS", 2)
    day_folder = tmp_path / "Clips-20260105"
    person = day_folder / "PersonA"
    person.mkdir(parents=True)
    first = person / "PersonA_260105_230000.mp4"
    switching = person / "PersonA_260105_230500.mp4"
    last = person / "PersonA_260105_230700.mp4"
    _make_simple_clip(first, 320, 240, "green", 30, 30)
    # 30 fps, 25 red at 320x240 then 17 blue at 200x150, whose first picture is
    # a white marker held for two source frames: 42 + 2 = 44 grid slots.
    _make_segments_clip(
        switching,
        [
            (320, 240, "red", 25, 30),
            (200, 150, "blue", 17, 30),
        ],
        held_first={1: "white"},
    )
    # A portrait Clip forces the day's square fit-and-pad box.
    _make_simple_clip(last, 150, 200, "yellow", 20, 25)
    expected_pictures = 30 + 44 + 24

    bin_box = _Bin(tmp_path / "bin")
    result = _run_real_day(day_folder, bin_box)
    assert result.exit_code == cleanup_engine.EXIT_COMPLETE, result.reason
    final = day_folder / "PersonA_20260105_230000.mp4"
    assert final.is_file()
    assert not first.exists() and not switching.exists() and not last.exists()
    _assert_exact_grid(final, expected_pictures)

    # Square box: markers from the switching Clip survive its internal change.
    probe = _run([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "frame=width,height", "-read_intervals", "%+#1",
        "-of", "csv=p=0", str(final),
    ])
    square = clip_normalizer.SQUARE
    assert probe.stdout.strip().startswith(f"{square.width},{square.height}")
    colours = _frame_rgb(final, [15, 40, 55, 56, 58, 80])
    palette = [
        ("green", (0, 128, 0)), ("red", (255, 0, 0)),
        ("white", (255, 255, 255)), ("blue", (0, 0, 255)),
        ("yellow", (255, 255, 0)),
    ]
    assert _nearest_colour(colours[15], palette) == "green"
    assert _nearest_colour(colours[40], palette) == "red"
    assert _nearest_colour(colours[55], palette) == "white"
    assert _nearest_colour(colours[56], palette) == "white"
    assert _nearest_colour(colours[58], palette) == "blue"
    assert _nearest_colour(colours[80], palette) == "yellow"

    note = (day_folder / "cleanup-day.txt").read_text(encoding="utf-8")
    lines = note.splitlines()
    merged_index = next(i for i, line in enumerate(lines) if line.startswith("MERGED"))
    recycled_indices = [
        i for i, line in enumerate(lines) if line.startswith("RECYCLED")
    ]
    promoted_index = next(
        i for i, line in enumerate(lines) if line.startswith("PROMOTED")
    )
    assert len(recycled_indices) == 3
    assert merged_index < min(recycled_indices)
    assert max(recycled_indices) < promoted_index


def _is_sound_correction(command):
    return any("apad=whole_len=" in str(part) for part in command)


def _mutating_baseline_runner(tool, *, baseline_sound=None, baseline_profile=None):
    """Record writes and optionally bend one baseline sound fact."""
    real = tool.__call__
    state = {"baseline_writes": 0, "correction_writes": 0}

    def runner(command):
        command = list(command)
        correction = _is_sound_correction(command)
        if correction:
            state["correction_writes"] += 1
        outcome = real(command)
        if outcome.return_code != 0:
            return outcome
        if (
            not correction
            and "-y" in command
            and "-i" in command
            and any(TEMP_PREFIX in str(part) for part in command)
        ):
            output = command[-1]
            state["baseline_writes"] += 1
            source = command[command.index("-i") + 1]
            facts = tool._lookup(tool.media, source)
            seconds = facts[1] if facts else 10.0
            if baseline_sound is not None:
                tool.sound_ends[output] = float(baseline_sound)
                tool.source_timings[output] = {
                    "start_time": 0,
                    "duration": max(seconds, float(baseline_sound)),
                    "video_start_time": 0,
                    "video_duration": seconds,
                    "audio_start_time": 0,
                    "audio_duration": float(baseline_sound),
                    "audio": (0, float(baseline_sound)),
                }
            if baseline_profile is not None:
                tool.sound_profiles[output] = baseline_profile
        return outcome

    runner.state = state
    return runner


def _single_rebuilt_person(tmp_path):
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "PersonA"
    person.mkdir()
    bin_folder = tmp_path / "recycle-bin"
    bin_folder.mkdir()
    tool = FakeRecordingTool()
    source = write_clip(
        person, "PersonA_260105_231500.mp4", tool, frames=300, seconds=10.0
    )
    tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 480)
    return day_folder, person, bin_folder, tool, source


@pytest.mark.parametrize(
    "start",
    [
        pytest.param(Fraction(0), id="zero"),
        pytest.param(Fraction(7, 2), id="positive-fractional"),
        pytest.param(Fraction(-5, 4), id="negative-fractional"),
        pytest.param(Fraction(5), id="positive"),
    ],
)
def test_route_accepts_signed_positive_negative_and_fractional_source_starts(
    tmp_path, start
):
    day_folder, person, bin_folder, tool, source = _single_rebuilt_person(tmp_path)
    tool.source_timings[str(source)] = {
        "start_time": start,
        "duration": Fraction(10),
        "video_time_base": (1, 1000),
        "video_start_time": start,
        "video_duration": Fraction(10),
        "audio_start_time": start,
        "audio_duration": Fraction(10),
        "audio": (start, Fraction(10)),
        "packets": [(start, Fraction(10))],
    }

    result = make_engine(day_folder, tool, bin_folder, FakeClock()).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    final = day_folder / "PersonA_20260105_231500.mp4"
    assert final.is_file()
    assert not source.exists()
    assert any(line.startswith("COMPLETE") for line in note_lines(day_folder))


def test_route_sound_needing_no_write_finishes_without_correction(tmp_path):
    day_folder, person, bin_folder, tool, source = _single_rebuilt_person(tmp_path)
    runner = _mutating_baseline_runner(tool)

    result = make_engine(
        day_folder, tool, bin_folder, FakeClock(), runner=runner
    ).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert runner.state["baseline_writes"] == 1
    assert runner.state["correction_writes"] == 0
    assert not source.exists()
    note = (day_folder / "cleanup-day.txt").read_text(encoding="utf-8")
    assert "sound rewritten once" not in note


def test_route_safely_corrects_short_sound_once_and_finishes(tmp_path):
    day_folder, person, bin_folder, tool, source = _single_rebuilt_person(tmp_path)
    runner = _mutating_baseline_runner(tool, baseline_sound=9.9)
    engine = make_engine(
        day_folder, tool, bin_folder, FakeClock(), runner=runner
    )
    original = engine._build_single_clip_command

    def legacy_build(source, output, moment, **kwargs):
        return legacy_target_command(
            original(source, output, moment, **kwargs), "9.900000"
        )

    engine._build_single_clip_command = legacy_build

    result = engine.run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert runner.state["baseline_writes"] == 1
    assert runner.state["correction_writes"] == 1
    assert (day_folder / "PersonA_20260105_231500.mp4").is_file()
    assert not source.exists()
    fixed = [
        line for line in note_lines(day_folder) if line.startswith("FIXED")
    ]
    assert len(fixed) == 1 and "sound rewritten once" in fixed[0]


def test_route_unproved_sound_holds_without_a_correction_write(tmp_path):
    day_folder, person, bin_folder, tool, source = _single_rebuilt_person(tmp_path)
    runner = _mutating_baseline_runner(
        tool, baseline_sound=9.9, baseline_profile="other_content"
    )
    engine = make_engine(
        day_folder, tool, bin_folder, FakeClock(), runner=runner
    )
    original = engine._build_single_clip_command

    def legacy_build(source, output, moment, **kwargs):
        return legacy_target_command(
            original(source, output, moment, **kwargs), "9.900000"
        )

    engine._build_single_clip_command = legacy_build

    result = engine.run()

    assert result.exit_code == EXIT_STOPPED
    assert runner.state["baseline_writes"] == 1
    assert runner.state["correction_writes"] == 0
    assert source.is_file() and source.read_bytes() == b"clip bytes"
    assert not list(day_folder.glob("PersonA_2026*.mp4"))
    assert not any(
        line.startswith(("FIXED", "MERGED", "RECYCLED", "COMPLETE"))
        for line in note_lines(day_folder)
    )


def test_android_write_and_converted_count_keep_the_old_timing_policy(tmp_path):
    day_folder, person, bin_folder, tool, source = _single_rebuilt_person(tmp_path)
    engine = make_engine(day_folder, tool, bin_folder, FakeClock())
    engine._file_ops = termux_day.TermuxFileOps(termux_storage.LocalStorageOS())

    result = engine.run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert engine._continuous_picture_clock() is False
    writes = [
        command
        for command in tool.commands
        if "-filter_complex" in command
        and "-y" in command
        and any(TEMP_PREFIX in str(part) for part in command)
    ]
    counts = [
        command
        for command in tool.commands
        if "-filter_complex" not in command
        and "-vf" in command
        and command[command.index("-vf") + 1] == "fps=30"
    ]
    assert writes and counts
    for command in writes + counts:
        assert "-reinit_filter:v:0" not in command
        assert "-fps_mode" not in command


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="no recording tool on this machine",
)
def test_intel_encoder_keeps_held_picture_across_size_change_when_available(
    tmp_path,
):
    clip_normalizer.reset_encoder_cache()
    intel = next(
        (
            encoder
            for encoder in clip_normalizer.H265_LADDER
            if encoder.name == "hevc_qsv"
        ),
        None,
    )
    if intel is None:
        pytest.skip("the Intel H.265 encoder is not configured")
    probe = subprocess.run(
        clip_normalizer.build_encoder_probe_command("ffmpeg", intel),
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if probe.returncode != 0:
        pytest.skip("the Intel H.265 encoder is unavailable on this machine")

    source = _make_segments_clip(
        tmp_path / "intel-source.mp4",
        [
            (320, 240, "red", 50, 25),
            (200, 150, "blue", 33, 25),
        ],
        held_first={1: "white"},
    )
    expected_pictures = 102
    count_command = cleanup_engine.build_converted_count_command(
        "ffmpeg", str(source), continuous_picture_clock=True
    )
    counted = _run(count_command)
    facts = cleanup_engine.parse_decoded_facts(counted.stdout)
    assert facts is not None and facts.frame_count == expected_pictures

    written = tmp_path / "intel-written.mp4"
    command = clip_normalizer.build_copy_command(
        str(source),
        str(written),
        MOMENT,
        clip_normalizer.LANDSCAPE,
        encoder=intel,
        sound=clip_normalizer.SoundFacts(
            picture_seconds=expected_pictures / 30, has_usable_sound=True
        ),
        continuous_picture_clock=True,
    )
    _run(command)
    _assert_exact_grid(written, expected_pictures)
    colours = _frame_rgb(written, [0, 60, 61, 65, 101])
    palette = [
        ("red", (255, 0, 0)),
        ("white", (255, 255, 255)),
        ("blue", (0, 0, 255)),
    ]
    assert _nearest_colour(colours[0], palette) == "red"
    assert _nearest_colour(colours[60], palette) == "white"
    assert _nearest_colour(colours[61], palette) == "white"
    assert _nearest_colour(colours[65], palette) == "blue"
    assert _nearest_colour(colours[101], palette) == "blue"


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="no recording tool on this machine",
)
def test_count_and_writer_agree_for_repeated_changes_and_stable_control(tmp_path):
    clip_normalizer.reset_encoder_cache()
    repeated = _make_segments_clip(tmp_path / "repeated.mp4", [
        (320, 240, "red", 25, 25),
        (200, 150, "blue", 20, 25),
        (240, 180, "green", 25, 25),
    ])
    stable = _make_simple_clip(tmp_path / "stable.mp4", 320, 240, "red", 50, 25)
    for source, expected in ((repeated, 84), (stable, 60)):
        # Use the independent count through the same public builder the engine
        # calls, then the Windows writer, and compare the written grid.
        count_command = cleanup_engine.build_converted_count_command(
            "ffmpeg", str(source), continuous_picture_clock=True
        )
        completed = subprocess.run(
            count_command, capture_output=True, text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert completed.returncode == 0, completed.stderr
        counted = cleanup_engine.parse_decoded_facts(completed.stdout)
        assert counted is not None
        assert counted.frame_count == expected

        written = tmp_path / (source.stem + "-written.mp4")
        command = clip_normalizer.build_copy_command(
            str(source), str(written), MOMENT, clip_normalizer.LANDSCAPE,
            encoder=clip_normalizer.CPU_ENCODER,
            sound=clip_normalizer.SoundFacts(
                picture_seconds=expected / 30, has_usable_sound=True
            ),
            continuous_picture_clock=True,
        )
        _run(command)
        _assert_exact_grid(written, expected)
