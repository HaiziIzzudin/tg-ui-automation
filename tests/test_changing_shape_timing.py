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
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import cleanup_engine
from core import clip_normalizer
from core import index_rebuild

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


def _make_segments_clip(path, segments, sound_frequency=440):
    """Write one Clip whose picture size changes between segments.

    Each segment is ``(width, height, colour, frames, rate)``. The picture-only
    segments are joined with the concat demuxer and stream copied, so the result
    is a real single H.264 stream whose SPS changes mid-file; the sound is added
    afterwards from one continuous tone.
    """
    path = Path(path)
    work = path.parent / (path.stem + "-segments")
    work.mkdir(parents=True, exist_ok=True)
    listed = []
    total_seconds = 0.0
    for index, (width, height, colour, frames, rate) in enumerate(segments):
        segment = work / f"segment-{index}.mp4"
        _run([
            "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y",
            "-f", "lavfi",
            "-i", f"color=c={colour}:s={width}x{height}:r={rate}:d={frames / rate + 1}",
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
    person = day_folder / "Alif"
    person.mkdir(parents=True)
    source = person / "Alif_260105_230000.mp4"
    # 25 fps, 50 red pictures at 320x240 then 33 blue at 200x150: 3.32 s.
    _make_segments_clip(source, [
        (320, 240, "red", 50, 25),
        (200, 150, "blue", 33, 25),
    ])
    expected_pictures = 100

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
    assert not (day_folder / "Alif_20260105_230000.mp4").exists()
    assert "Fixed Copy check refused it" in "\n".join(old_result.summary.unfinished)
    monkeypatch.undo()

    # New Windows route: same generated Clip finishes with every converted
    # picture, exact zero-based 30 fps grid, retained sound and disposition order.
    bin_box = _Bin(tmp_path / "bin-new")
    result = _run_real_day(day_folder, bin_box)
    assert result.exit_code == cleanup_engine.EXIT_COMPLETE, result.reason
    final = day_folder / "Alif_20260105_230000.mp4"
    assert final.is_file()
    assert not source.exists()
    _assert_exact_grid(final, expected_pictures)

    colours = _frame_rgb(final, [0, 55, 65, 99])
    palette = [("red", (255, 0, 0)), ("blue", (0, 0, 255))]
    assert _nearest_colour(colours[0], palette) == "red"
    assert _nearest_colour(colours[55], palette) == "red"
    assert _nearest_colour(colours[65], palette) == "blue"
    assert _nearest_colour(colours[99], palette) == "blue"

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
    person = day_folder / "Alif"
    person.mkdir(parents=True)
    first = person / "Alif_260105_230000.mp4"
    switching = person / "Alif_260105_230500.mp4"
    last = person / "Alif_260105_230700.mp4"
    _make_simple_clip(first, 320, 240, "green", 30, 30)
    # 30 fps, 25 red at 320x240 then 17 blue at 200x150: 1.4 s = 42 pictures.
    _make_segments_clip(switching, [
        (320, 240, "red", 25, 30),
        (200, 150, "blue", 17, 30),
    ])
    # A portrait Clip forces the day's square fit-and-pad box.
    _make_simple_clip(last, 150, 200, "yellow", 20, 25)
    expected_pictures = 30 + 42 + 24

    bin_box = _Bin(tmp_path / "bin")
    result = _run_real_day(day_folder, bin_box)
    assert result.exit_code == cleanup_engine.EXIT_COMPLETE, result.reason
    final = day_folder / "Alif_20260105_230000.mp4"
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
    colours = _frame_rgb(final, [15, 35, 60, 80])
    palette = [
        ("green", (0, 128, 0)), ("red", (255, 0, 0)),
        ("blue", (0, 0, 255)), ("yellow", (255, 255, 0)),
    ]
    assert _nearest_colour(colours[15], palette) == "green"
    assert _nearest_colour(colours[35], palette) == "red"
    assert _nearest_colour(colours[60], palette) == "blue"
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
