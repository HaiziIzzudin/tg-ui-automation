"""End-to-end Android day wiring through the shared engine with generated media.

These tests run on Windows with real FFmpeg where available, the injectable
platform seams for simulated Termux, and the real temporary-folder storage
adapter.  Real phone validation is ticket 09.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import cleanup_engine, termux_entry, termux_settings, termux_storage
from core.termux_settings import CleanupSettings


def _real_tools_available():
    return shutil.which("ffmpeg") and shutil.which("ffprobe")


needs_real_tools = pytest.mark.skipif(
    not _real_tools_available(), reason="real ffmpeg and ffprobe are not installed"
)


def _ffmpeg(*args):
    completed = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    return completed


def make_clip(
    path,
    *,
    seconds=0.6,
    size="1280x720",
    rate=30,
    audio=True,
    black=False,
    video=True,
):
    path.parent.mkdir(parents=True, exist_ok=True)
    args = []
    if video:
        source = (
            f"color=c=black:s={size}:r={rate}:d={seconds}"
            if black
            else f"testsrc2=s={size}:r={rate}:d={seconds}"
        )
        args += ["-f", "lavfi", "-i", source]
    if audio:
        sound = (
            f"anullsrc=r=48000:cl=stereo:d={seconds}"
            if black
            else f"sine=frequency=440:sample_rate=48000:duration={seconds}"
        )
        args += ["-f", "lavfi", "-i", sound]
    if video:
        args += [
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
            "-profile:v", "high", "-pix_fmt", "yuv420p",
        ]
    if audio:
        args += ["-c:a", "aac", "-b:a", "192k"]
    if not audio:
        args += ["-an"]
    if not video:
        args += ["-vn"]
    args.append(str(path))
    _ffmpeg(*args)
    return str(path)


def make_rotated(source, destination, angle):
    Path(destination).parent.mkdir(parents=True, exist_ok=True)
    _ffmpeg(
        "-display_rotation", str(angle), "-i", str(source),
        "-c", "copy", str(destination),
    )
    return str(destination)


def corrupt_audio_packet(path):
    probed = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "a:0",
            "-show_entries", "packet=pos,size", "-of", "json", str(path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    packets = json.loads(probed.stdout)["packets"]
    middle = packets[len(packets) // 2]
    pos = int(middle["pos"])
    size = int(middle["size"])
    data = bytearray(Path(path).read_bytes())
    for offset in range(pos, min(len(data), pos + size)):
        data[offset] = 0xFF
    Path(path).write_bytes(data)
    return str(path)


def make_day(tmp_path, originals="keep", **overrides):
    home = tmp_path / "home"
    home.mkdir()
    staging = home / "tg-ui-automation-staging"
    staging.mkdir()
    day = staging / "Recordings-20260105"
    day.mkdir()
    values = dict(
        log_level="INFO",
        ffmpeg_path=shutil.which("ffmpeg") or "ffmpeg",
        disk_warn_gb=10.0,
        disk_stop_gb=2.0,
        empty_clips="drop",
        thin_days="keep-going",
        pictureless_day_file="black",
        stray_day_file="adopt",
        leftover_originals="finish",
        staging_root=str(staging),
        originals=originals,
        untrunc_path=None,
    )
    values.update(overrides)
    settings = CleanupSettings(**values)
    adapter = termux_storage.LocalStorageOS()
    admission = termux_storage.TermuxFolderAdmission(
        settings,
        home=str(home),
        os_adapter=adapter,
        free_space_bytes=lambda folder: 100 * 1024 ** 3,
    )
    return home, staging, day, settings, admission, adapter


def run_day(day, settings, admission, **kwargs):
    kwargs.setdefault("sleep", lambda seconds: None)
    kwargs.setdefault("clock", lambda: 1000.0)
    return termux_entry.run_cleanup(
        str(day), settings, admission=admission, **kwargs
    )


def probe_json(path, *args):
    completed = subprocess.run(
        ["ffprobe", "-v", "error", *args, "-of", "json", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    return json.loads(completed.stdout)


def video_shape(path):
    data = probe_json(path, "-select_streams", "v:0", "-show_entries", "stream=width,height")
    stream = data["streams"][0]
    return (int(stream["width"]), int(stream["height"]))


def video_stream(path):
    data = probe_json(
        path,
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height,avg_frame_rate,codec_name,nb_read_packets",
        "-count_packets",
    )
    return data["streams"][0]


def creation_time(path):
    data = probe_json(path, "-show_entries", "format_tags=creation_time")
    return data["format"]["tags"]["creation_time"]


@needs_real_tools
class TestGeneratedHealthyDays:
    def test_single_exact_box_clip_is_copied_with_wall_clock_name_and_metadata(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        person = day / "Alice"
        source = make_clip(
            person / "Alice_20260105_010203.mp4", size="1280x720", rate=25
        )
        before_bytes = Path(source).read_bytes()
        report = run_day(day, settings, admission)
        assert report.exit_code == 0, report.lines
        day_file = day / "Alice_20260105_010203.mp4"
        assert day_file.is_file()
        stream = video_stream(day_file)
        assert (int(stream["width"]), int(stream["height"])) == (1280, 720)
        assert stream["avg_frame_rate"] == "25/1"
        assert stream["codec_name"] == "h264"
        assert "2026-01-05 01:02:03" in creation_time(day_file)
        # Copy keeps the recorder's bytes for the picture and the original stays.
        assert Path(source).read_bytes() == before_bytes
        assert source in [str(p) for p in day.rglob("*.mp4")]
        note = (day / "cleanup-day.txt").read_text(encoding="utf-8")
        assert "FIXED     Alice_20260105_010203.mp4" in note
        assert "COMPLETE" in note
        assert "kept on purpose" in note
        assert any("kept in place on purpose" in line for line in report.lines)

    def test_single_non_box_clip_is_reencoded_into_wide_box(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        person = day / "Alice"
        make_clip(person / "Alice_20260105_010203.mp4", size="640x360", rate=25)
        report = run_day(day, settings, admission)
        assert report.exit_code == 0, report.lines
        day_file = day / "Alice_20260105_010203.mp4"
        stream = video_stream(day_file)
        assert (int(stream["width"]), int(stream["height"])) == (1280, 720)
        assert stream["avg_frame_rate"] == "30/1"

    def test_rotated_displayed_shape_selects_portrait_day_box(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        person = day / "Alice"
        plain = make_clip(
            tmp_path / "plain.mp4", size="640x360", seconds=0.5, audio=False
        )
        make_rotated(plain, person / "Alice_20260105_010203.mp4", 90)
        report = run_day(day, settings, admission)
        assert report.exit_code == 0, report.lines
        day_file = day / "Alice_20260105_010203.mp4"
        assert video_shape(day_file) == (720, 1280)
        assert not list(day.rglob("*.png"))

    def test_mixed_wide_and_portrait_day_is_square_with_expected_count_and_sound_end(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        person = day / "Alice"
        make_clip(person / "Alice_20260105_010203.mp4", size="1280x720", seconds=0.5, audio=False)
        make_clip(person / "Alice_20260105_010304.mp4", size="720x1280", seconds=0.5, audio=False)
        report = run_day(day, settings, admission)
        assert report.exit_code == 0, report.lines
        day_file = day / "Alice_20260105_010203.mp4"
        assert video_shape(day_file) == (1280, 1280)
        assert "2026-01-05 01:02:03" in creation_time(day_file)
        note = (day / "cleanup-day.txt").read_text(encoding="utf-8")
        assert "MERGED    Alice_20260105_010203.mp4" in note
        stream = video_stream(day_file)
        assert int(stream["nb_read_packets"]) == 30

    def test_grouped_join_keeps_exact_picture_count_and_sound_end(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cleanup_engine, "MERGE_GROUP_MAX_CLIPS", 2)
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        person = day / "Alice"
        for index, minute in enumerate(("010203", "010304", "010405")):
            make_clip(
                person / f"Alice_20260105_{minute}.mp4",
                size="1280x720",
                seconds=0.4,
            )
        report = run_day(day, settings, admission)
        assert report.exit_code == 0, report.lines
        day_file = day / "Alice_20260105_010203.mp4"
        stream = video_stream(day_file)
        assert int(stream["nb_read_packets"]) == 36
        from core import termux_media, termux_toolchain

        toolchain = termux_toolchain.resolve_toolchain(
            settings.ffmpeg_path, runner=termux_media.OwnedToolRunner()
        ).toolchain
        audio = termux_toolchain.probe_audio(
            toolchain.ffmpeg_path,
            toolchain.ffprobe_path,
            str(day_file),
            termux_media.OwnedToolRunner(),
        )
        assert audio.case == termux_toolchain.AUDIO_HEALTHY
        assert abs(audio.seconds - 1.2) <= 1.0 / 30 + 0.06
        note = (day / "cleanup-day.txt").read_text(encoding="utf-8")
        assert "MERGED    Alice_20260105_010203.mp4" in note

    def test_corrupt_sound_clip_stays_unfinished_and_original_is_kept(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        source = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4",
            size="1280x720",
            seconds=0.6,
        )
        corrupt_audio_packet(source)
        report = run_day(day, settings, admission)
        assert report.exit_code == 1, report.lines
        assert not (day / "Alice_20260105_010203.mp4").exists()
        assert Path(source).is_file()
        note = (day / "cleanup-day.txt").read_text(encoding="utf-8")
        assert "LOST" not in note
        assert "EMPTY" not in note
        assert "ATTEMPT" not in note
        assert "UNREADABLE" in note
        assert any(
            "sound could not be decoded" in line
            for line in report.lines
        )

    def test_empty_generated_day_is_settled_with_no_day_file(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        person = day / "Alice"
        original = make_clip(
            person / "Alice_20260105_010203.mp4",
            seconds=1.0,
            black=True,
        )
        report = run_day(day, settings, admission)
        assert report.exit_code == 0, report.lines
        assert not (day / "Alice_20260105_010203.mp4").exists()
        assert Path(original).exists()
        note = (day / "cleanup-day.txt").read_text(encoding="utf-8")
        assert "EMPTY" in note
        assert "COMPLETE" in note
        assert any("settled" in line.lower() and "1" in line for line in report.lines)

    def test_pictureless_sound_only_clip_gets_black_picture_day_file(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        person = day / "Alice"
        make_clip(
            person / "Alice_20260105_010203.mp4",
            seconds=0.4,
            audio=True,
            video=False,
        )
        report = run_day(day, settings, admission)
        assert report.exit_code == 0, report.lines
        day_file = day / "Alice_20260105_010203.mp4"
        assert day_file.is_file()
        assert video_shape(day_file) == (1280, 720)
        note = (day / "cleanup-day.txt").read_text(encoding="utf-8")
        assert "FIXED" in note
        assert "BLACK" in note


class RecordingTools:
    """Wrap the real owned runner, recording lease use and optional faults."""

    def __init__(self, *, fault=None, cancel_records=None):
        from core import termux_media

        self._inner = termux_media.OwnedToolRunner()
        self._fault = fault
        self.lease_observations = []
        self.run_calls = []
        self.cancelled = False
        self.cancel_records = cancel_records if cancel_records is not None else []

    def cancel(self):
        self.cancelled = True
        self.cancel_records.append(True)
        self._inner.cancel()

    def prove_ready(self, settings, *, lease=None):
        self.lease_observations.append(
            ("prove_ready", bool(getattr(lease, "held", False)), lease)
        )
        return self._inner.prove_ready(settings, lease=lease)

    def run(
        self,
        command,
        *,
        lease=None,
        deadline_seconds=None,
        watch_progress=False,
        reducer=None,
    ):
        self.lease_observations.append(
            ("run", bool(getattr(lease, "held", False)), lease)
        )
        self.run_calls.append(tuple(command))
        if self._fault is not None:
            outcome = self._fault(
                command,
                lease=lease,
                deadline_seconds=deadline_seconds,
                watch_progress=watch_progress,
                reducer=reducer,
            )
            if outcome is not None:
                return outcome
        return self._inner.run(
            command,
            lease=lease,
            deadline_seconds=deadline_seconds,
            watch_progress=watch_progress,
            reducer=reducer,
        )


class ScriptedGuard:
    """A staged-input guard whose answers a test scripts by stage and call."""

    def __init__(self, *, fail_wait=False, fail_processing=False, fail_commit=False):
        from core import termux_storage

        self.fail_wait = fail_wait
        self.fail_processing = fail_processing
        self.fail_commit = fail_commit
        self.calls = []
        self.moves = []

    def wait_for_stability(self):
        from core import termux_storage

        self.calls.append("wait")
        if self.fail_wait:
            return termux_storage.StabilityResult(
                stable=False,
                changes=(
                    termux_storage.InputChange(
                        "changed", "Alice/Alice_20260105_010203.mp4",
                        "the file's size or modification time changed",
                    ),
                ),
            )
        return termux_storage.StabilityResult(stable=True, snapshot=None)

    def recheck_processing(self):
        from core import termux_storage

        self.calls.append("processing")
        if self.fail_processing:
            return (
                termux_storage.InputChange(
                    "changed", "Alice/Alice_20260105_010203.mp4",
                    "the file's size or modification time changed",
                ),
            )
        return ()

    def recheck_commit(self):
        from core import termux_storage

        self.calls.append("commit")
        if self.fail_commit:
            return (
                termux_storage.InputChange(
                    "changed", "Alice/Alice_20260105_010203.mp4",
                    "the file's size or modification time changed",
                ),
            )
        return ()

    def commit_move(self, source, destination=None):
        self.moves.append((source, destination))


def note_text(day):
    path = day / "cleanup-day.txt"
    return path.read_text(encoding="utf-8") if path.exists() else ""


@needs_real_tools
class TestLeaseAndStagedInput:
    def test_lease_is_held_through_probes_and_tools_and_released_after(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        tools = RecordingTools()
        report = run_day(day, settings, admission, tools=tools)
        assert report.exit_code == 0, report.lines
        assert tools.lease_observations
        assert all(held for _what, held, _lease in tools.lease_observations)
        leases = {id(lease) for _what, _held, lease in tools.lease_observations}
        assert len(leases) == 1
        lease = tools.lease_observations[0][2]
        assert getattr(lease, "held", False) is False
        # While it was held the lease exposed the lock descriptor children inherit.
        held_leases = {
            id(item[2]) for item in tools.lease_observations if item[1]
        }
        assert held_leases

    def test_busy_folder_refuses_before_tools_or_changes(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        held = admission.admit(str(day), for_run=True)
        assert held.admitted
        try:
            tools = RecordingTools()
            report = run_day(day, settings, admission, tools=tools)
            assert report.exit_code == 1
            assert any("already working" in line for line in report.lines)
            assert tools.run_calls == []
            assert Path(original).exists()
            assert not (day / "Alice_20260105_010203.mp4").exists()
        finally:
            held.lease.release()

    def test_changed_input_before_processing_leaves_no_permanent_verdict(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=1.0, black=True)
        guard = ScriptedGuard(fail_processing=True)
        report = run_day(day, settings, admission, input_guard=guard)
        assert report.exit_code == 1
        assert any("changed" in line.lower() for line in report.lines)
        note = note_text(day)
        for mark in ("EMPTY", "LOST", "FIXED", "MERGED", "COMPLETE"):
            assert mark not in note
        assert Path(original).exists()

    def test_changed_input_before_verdict_stops_without_empty_mark(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=1.0, black=True)
        guard = ScriptedGuard(fail_commit=True)
        report = run_day(day, settings, admission, input_guard=guard)
        assert report.exit_code == 1
        note = note_text(day)
        for mark in ("EMPTY", "LOST", "FIXED", "MERGED", "COMPLETE"):
            assert mark not in note
        assert Path(original).exists()

    def test_changed_input_before_promotion_leaves_no_publication(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        guard = ScriptedGuard(fail_commit=True)
        report = run_day(day, settings, admission, input_guard=guard)
        assert report.exit_code == 1
        assert not (day / "Alice_20260105_010203.mp4").exists()
        note = note_text(day)
        for mark in ("FIXED", "MERGED", "COMPLETE"):
            assert mark not in note
        assert Path(original).exists()

    def test_changed_input_during_wait_stops_before_any_work(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        guard = ScriptedGuard(fail_wait=True)
        report = run_day(day, settings, admission, input_guard=guard)
        assert report.exit_code == 1
        assert "wait" in guard.calls
        assert note_text(day) == ""
        assert Path(original).exists()

    def test_timeout_during_encoding_leaves_original_and_no_publication(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        from core import termux_media

        def fault(command, **kwargs):
            text = [str(part) for part in command]
            if any(part.endswith(".mp4") and ".daycleanup-tmp-" in part for part in text):
                return termux_media.ToolResult(
                    return_code=-1,
                    output="",
                    problem=termux_media.TOOL_TIMED_OUT_PROBLEM,
                )
            return None

        tools = RecordingTools(fault=fault)
        report = run_day(day, settings, admission, tools=tools)
        assert report.exit_code == 1
        assert not (day / "Alice_20260105_010203.mp4").exists()
        note = note_text(day)
        for mark in ("FIXED", "MERGED", "COMPLETE"):
            assert mark not in note
        assert Path(original).exists()

    def test_interrupt_during_encoding_stops_owned_tools_without_publication(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)

        def fault(command, **kwargs):
            text = [str(part) for part in command]
            if any(part.endswith(".mp4") and ".daycleanup-tmp-" in part for part in text):
                raise KeyboardInterrupt()
            return None

        tools = RecordingTools(fault=fault)
        report = run_day(day, settings, admission, tools=tools)
        assert report.exit_code == 1
        assert tools.cancelled
        assert not (day / "Alice_20260105_010203.mp4").exists()
        assert Path(original).exists()
        for mark in ("FIXED", "MERGED", "COMPLETE"):
            assert mark not in note_text(day)


@needs_real_tools
class TestPublicationAndFailureHandling:
    def test_occupied_unrecorded_day_file_is_fail_closed_and_untouched(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        sentinel = day / "Alice_20260105_010203.mp4"
        sentinel.write_bytes(b"occupied by someone else")
        report = run_day(day, settings, admission)
        assert report.exit_code == 1
        assert sentinel.read_bytes() == b"occupied by someone else"
        note = note_text(day)
        for mark in ("FIXED", "MERGED", "COMPLETE"):
            assert mark not in note
        assert Path(original).exists()

    def test_no_replace_move_does_not_overwrite_file_created_before_publish(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        from core import termux_day

        class RacingDisposition(termux_day.KeepOriginalsDisposition):
            def before_publish(self, context):
                Path(context.final_path).write_bytes(b"arrived first")
                return None

        report = run_day(
            day, settings, admission, disposition=RacingDisposition()
        )
        assert report.exit_code == 1
        occupied = day / "Alice_20260105_010203.mp4"
        assert occupied.read_bytes() == b"arrived first"
        note = note_text(day)
        for mark in ("FIXED", "MERGED", "COMPLETE"):
            assert mark not in note
        assert Path(original).exists()

    def test_failed_read_back_rolls_back_own_result_and_keeps_originals(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        final_path = str(day / "Alice_20260105_010203.mp4")
        from core import termux_media

        def fault(command, **kwargs):
            text = [str(part) for part in command]
            if final_path in text:
                return termux_media.ToolResult(
                    return_code=-1,
                    output="",
                    problem=termux_media.TOOL_TIMED_OUT_PROBLEM,
                )
            return None

        tools = RecordingTools(fault=fault)
        report = run_day(day, settings, admission, tools=tools)
        assert report.exit_code == 1
        assert not Path(final_path).exists()
        scratch = [
            p for p in (day / "Alice").iterdir()
            if p.name.startswith(".daycleanup-tmp-")
        ]
        assert scratch, "the failed result was parked back in owned scratch"
        assert Path(original).exists()
        note = note_text(day)
        for mark in ("FIXED", "MERGED", "COMPLETE"):
            assert mark not in note

    def test_failed_read_back_does_not_move_a_file_that_is_not_ours(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        final_path = str(day / "Alice_20260105_010203.mp4")
        from core import termux_media, termux_day

        class RememberTemp(termux_day.KeepOriginalsDisposition):
            temporary = ""

            def before_publish(self, context):
                self.temporary = context.temporary_path
                return None

        disposition = RememberTemp()

        def fault(command, **kwargs):
            text = [str(part) for part in command]
            if final_path in text:
                # Occupy the rollback destination before the read-back fails.
                Path(disposition.temporary).write_bytes(b"occupied scratch")
                return termux_media.ToolResult(
                    return_code=-1,
                    output="",
                    problem=termux_media.TOOL_TIMED_OUT_PROBLEM,
                )
            return None

        tools = RecordingTools(fault=fault)
        report = run_day(
            day, settings, admission, tools=tools, disposition=disposition
        )
        assert report.exit_code == 1
        assert Path(final_path).exists()
        assert Path(final_path).read_bytes() != b"occupied scratch"
        assert Path(disposition.temporary).read_bytes() == b"occupied scratch"
        assert Path(original).exists()
        for mark in ("FIXED", "MERGED", "COMPLETE"):
            assert mark not in note_text(day)

    def test_publication_syncs_the_file_folders_and_note_mark(self, tmp_path, monkeypatch):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        from core import termux_day

        synced_files = []
        synced_dirs = []
        original_sync_file = termux_day.TermuxFileOps.sync_file
        original_sync_dir = termux_day.TermuxFileOps.sync_dir

        def sync_file(self, path):
            synced_files.append(os.path.abspath(path))
            original_sync_file(self, path)

        def sync_dir(self, path):
            synced_dirs.append(os.path.abspath(path))
            original_sync_dir(self, path)

        monkeypatch.setattr(termux_day.TermuxFileOps, "sync_file", sync_file)
        monkeypatch.setattr(termux_day.TermuxFileOps, "sync_dir", sync_dir)
        report = run_day(day, settings, admission)
        assert report.exit_code == 0, report.lines
        final_path = os.path.abspath(str(day / "Alice_20260105_010203.mp4"))
        person_folder = os.path.abspath(str(day / "Alice"))
        assert final_path in synced_files
        assert os.path.abspath(str(day)) in synced_dirs
        assert person_folder in synced_dirs
        note = note_text(day)
        assert "FIXED     Alice_20260105_010203.mp4" in note
        assert "COMPLETE" in note

    def test_second_keep_run_is_already_complete_and_changes_nothing(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        first = run_day(day, settings, admission)
        assert first.exit_code == 0, first.lines
        day_file = day / "Alice_20260105_010203.mp4"
        before_note = note_text(day)
        before_stat = day_file.stat()
        second = run_day(day, settings, admission)
        assert second.exit_code == 0, second.lines
        assert note_text(day) == before_note
        assert day_file.stat().st_mtime_ns == before_stat.st_mtime_ns
        assert any("already complete" in line.lower() for line in second.lines)
        assert any("Kept on purpose" in line for line in second.lines)

    def test_missing_recorded_day_file_is_fail_closed(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        (day / "cleanup-day.txt").write_text(
            "FIXED     Alice_20260105_010203.mp4  single-clip, 0.4 seconds\n",
            encoding="utf-8",
        )
        report = run_day(day, settings, admission)
        assert report.exit_code == 1
        assert any("not at the top" in line for line in report.lines)
        assert Path(original).exists()
        assert not (day / "Alice_20260105_010203.mp4").exists()

    def test_note_path_escaping_the_day_folder_stops_safely(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        note_path = day / "cleanup-day.txt"
        original_note = "FIXED     ../outside.mp4  single-clip, 0.4 seconds\n"
        note_path.write_text(original_note, encoding="utf-8")
        report = run_day(day, settings, admission)
        assert report.exit_code == 1
        assert note_path.read_text(encoding="utf-8") == original_note
        assert Path(original).exists()
        assert not (day / "Alice_20260105_010203.mp4").exists()

    def test_tool_fault_during_probe_writes_no_verdict_or_success_mark(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        from core import termux_media

        def fault(command, **kwargs):
            text = [str(part) for part in command]
            if "-map" in text and "0:v:0" in text and "-f" in text and "null" in text:
                return termux_media.ToolResult(
                    return_code=-1, output="", problem=termux_media.TOOL_TIMED_OUT_PROBLEM
                )
            return None

        tools = RecordingTools(fault=fault)
        report = run_day(day, settings, admission, tools=tools)
        assert report.exit_code == 1
        note = note_text(day)
        for mark in ("EMPTY", "LOST", "FIXED", "MERGED", "COMPLETE"):
            assert mark not in note
        assert Path(original).exists()

    def test_permission_fault_during_durability_leaves_no_success_mark(self, tmp_path, monkeypatch):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        from core import termux_day

        original_sync = termux_day.TermuxFileOps.sync_file

        def failing_sync(self, path):
            if str(path).endswith(".mp4"):
                raise OSError("permission denied on the final file")
            return original_sync(self, path)

        monkeypatch.setattr(termux_day.TermuxFileOps, "sync_file", failing_sync)
        report = run_day(day, settings, admission)
        assert report.exit_code == 1
        assert not (day / "Alice_20260105_010203.mp4").exists()
        note = note_text(day)
        for mark in ("EMPTY", "LOST", "FIXED", "MERGED", "COMPLETE"):
            assert mark not in note
        assert Path(original).exists()

    def test_disk_floor_fault_refuses_before_changes(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(
            tmp_path, disk_stop_gb=1000000.0, disk_warn_gb=2000000.0
        )
        original = make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        report = run_day(day, settings, admission)
        assert report.exit_code == 1
        assert report.lines
        assert note_text(day) == ""
        assert Path(original).exists()

    def test_move_to_recovery_moves_originals_to_private_recovery(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(
            tmp_path, originals="move-to-recovery"
        )
        original = make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        report = run_day(day, settings, admission)
        assert report.exit_code == 0, report.lines
        text = " ".join(report.lines)
        assert "moved to private recovery" in text
        assert ".cleanup-recovery" in text
        assert not Path(original).exists()
        assert note_text(day).count("RECYCLED") == 1
        assert "moved to private recovery" in note_text(day)


@needs_real_tools
class TestOwnedScratchSweep:
    def test_old_owned_scratch_is_swept_and_unowned_scratch_is_kept(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        person = day / "Alice"
        old_scratch = person / (termux_storage.TEMP_PREFIX + "old.mp4")
        old_scratch.write_bytes(b"owned old scratch")
        unowned = person / (termux_storage.TEMP_PREFIX + "unowned.mp4")
        unowned.write_bytes(b"unowned scratch")

        admitted = admission.admit(str(day), for_run=True)
        assert admitted.admitted is True, admitted.reason
        identity = admitted.lease.identity_key
        admitted.lease.release()
        ledger = termux_storage.ScratchLedger(
            termux_storage.scratch_ledger_dir_for(str(home)),
            day_identity=identity,
        )
        ledger.register("Alice/" + old_scratch.name, "old-run", now=100.0)

        report = run_day(day, settings, admission)

        assert report.exit_code == 0, report.lines
        assert not old_scratch.exists()
        assert unowned.exists()
        assert unowned.read_bytes() == b"unowned scratch"
        remaining = [record.relative_path for record in ledger.records()]
        assert "Alice/" + old_scratch.name not in remaining

    def test_interrupted_run_scratch_is_registered_and_swept_on_the_next_run(
        self, tmp_path
    ):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        original = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        final_path = str(day / "Alice_20260105_010203.mp4")
        from core import termux_media

        def fault(command, **kwargs):
            text = [str(part) for part in command]
            if final_path in text:
                return termux_media.ToolResult(
                    return_code=-1,
                    output="",
                    problem=termux_media.TOOL_TIMED_OUT_PROBLEM,
                )
            return None

        first = run_day(
            day, settings, admission, tools=RecordingTools(fault=fault)
        )
        assert first.exit_code == 1
        scratch = [
            path
            for path in day.rglob(termux_storage.TEMP_PREFIX + "*")
            if path.is_file()
        ]
        assert scratch, "the interrupted run left owned scratch"
        assert Path(original).exists()

        second = run_day(day, settings, admission)

        assert second.exit_code == 0, second.lines
        assert not [
            path
            for path in day.rglob(termux_storage.TEMP_PREFIX + "*")
            if path.is_file()
        ]
        assert (day / "Alice_20260105_010203.mp4").is_file()


class TestEngineRunnerContract:
    def _good_mp4(self, tmp_path):
        path = tmp_path / "clip.mp4"
        path.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom")
        return str(path)

    def test_measurement_commands_get_the_long_deadline_not_the_short_probe_limit(
        self, tmp_path
    ):
        from types import SimpleNamespace
        from core import termux_day, termux_media

        calls = []

        class Tools:
            def run(
                self,
                command,
                *,
                lease=None,
                deadline_seconds=None,
                watch_progress=False,
                reducer=None,
            ):
                calls.append((tuple(command), deadline_seconds, watch_progress))
                return termux_media.ToolResult(return_code=0, output="")

        lease = SimpleNamespace(folder=str(tmp_path))
        runner = termux_day.TermuxEngineRunner(
            Tools(), lease, long_deadline_seconds=777.0
        )
        source = self._good_mp4(tmp_path)
        commands = [
            cleanup_engine.build_decoded_facts_command("ffmpeg", source),
            cleanup_engine.build_converted_count_command("ffmpeg", source),
            cleanup_engine.build_tolerant_read_command("ffmpeg", source),
        ]
        for command in commands:
            runner(command)
        runner(["ffmpeg", "-i", source], watch_progress=True)
        assert [call[1] for call in calls[:3]] == [777.0, 777.0, 777.0]
        assert all(call[2] is False for call in calls[:3])
        assert calls[3][1] is None and calls[3][2] is True

    def test_media_command_validation_runs_on_the_engine_execution_path(
        self, tmp_path
    ):
        from types import SimpleNamespace
        from core import termux_day, termux_media, termux_toolchain

        ran = []

        class Tools:
            def run(
                self,
                command,
                *,
                lease=None,
                deadline_seconds=None,
                watch_progress=False,
                reducer=None,
            ):
                ran.append(tuple(command))
                return termux_media.ToolResult(return_code=0, output="")

        lease = SimpleNamespace(folder=str(tmp_path))
        runner = termux_day.TermuxEngineRunner(Tools(), lease)
        source = self._good_mp4(tmp_path)

        runner(["ffmpeg", "-i", source, "-f", "null", "-"])
        runner([
            "ffmpeg", "-f", "lavfi", "-i", "color=c=black:s=16x16",
            "-f", "null", "-",
        ])
        with pytest.raises(termux_toolchain.InvalidMediaInput):
            runner(["ffmpeg", "-i", "http://example.test/a.mp4"])
        assert len(ran) == 2

    def test_generated_concat_list_validates_against_the_day_folder(self, tmp_path):
        from types import SimpleNamespace
        from core import termux_day, termux_media

        from core import clip_normalizer

        work = tmp_path / "work"
        work.mkdir()
        source = self._good_mp4(work)
        output = str(work / "out.mp4")
        list_path = work / (".daycleanup-tmp-join-01.txt")
        list_path.write_text(
            "ffconcat version 1.0\n"
            f"file '{source.replace(os.sep, '/')}'\n",
            encoding="utf-8",
        )
        ran = []

        class Tools:
            def run(
                self,
                command,
                *,
                lease=None,
                deadline_seconds=None,
                watch_progress=False,
                reducer=None,
            ):
                ran.append(tuple(command))
                return termux_media.ToolResult(return_code=0, output="")

        lease = SimpleNamespace(folder=str(work))
        runner = termux_day.TermuxEngineRunner(Tools(), lease)
        command = clip_normalizer.build_group_join_command(
            str(list_path),
            output,
            clip_normalizer.CAPABILITY_CREATION_TIME,
        )
        runner(command)
        assert len(ran) == 1


@needs_real_tools
class TestMachineToolFaultPreservation:
    def test_measurement_timeout_is_a_machine_fault_with_reason_and_keeps_original(
        self, tmp_path
    ):
        home, staging, day, settings, admission, adapter = make_day(
            tmp_path, originals="move-to-recovery"
        )
        original = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        from core import termux_media

        def fault(command, **kwargs):
            text = [str(part) for part in command]
            if (
                "-progress" in text
                and "0:v:0" in text
                and str(original) in text
            ):
                return termux_media.ToolResult(
                    return_code=-1,
                    output="",
                    problem=termux_media.TOOL_TIMED_OUT_PROBLEM,
                )
            return None

        report = run_day(
            day, settings, admission, tools=RecordingTools(fault=fault)
        )

        assert report.exit_code == 1
        joined = " ".join(report.lines)
        assert "did not finish in time" in joined
        note = note_text(day)
        for mark in ("UNREADABLE", "EMPTY", "LOST", "FIXED", "MERGED", "COMPLETE"):
            assert mark not in note
        assert Path(original).exists()

    def test_watched_job_timeout_is_a_machine_fault_with_reason_and_keeps_original(
        self, tmp_path
    ):
        home, staging, day, settings, admission, adapter = make_day(
            tmp_path, originals="move-to-recovery"
        )
        original = make_clip(
            day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4
        )
        from core import termux_media

        def fault(command, **kwargs):
            text = [str(part) for part in command]
            if any(
                part.endswith(".mp4") and ".daycleanup-tmp-" in part
                for part in text
            ):
                return termux_media.ToolResult(
                    return_code=-1,
                    output="",
                    problem=termux_media.TOOL_TIMED_OUT_PROBLEM,
                )
            return None

        report = run_day(
            day, settings, admission, tools=RecordingTools(fault=fault)
        )

        assert report.exit_code == 1
        joined = " ".join(report.lines)
        assert "did not finish in time" in joined
        note = note_text(day)
        for mark in ("UNREADABLE", "EMPTY", "LOST", "FIXED", "MERGED", "COMPLETE"):
            assert mark not in note
        assert Path(original).exists()


@needs_real_tools
class TestExtensionPoints:
    def test_custom_repair_readiness_is_asked_and_can_fail_readiness(self):
        from core import termux_media, termux_entry, termux_repair

        class RecordingRepair:
            def __init__(self, ready, problem=""):
                self.calls = 0
                self.ready = ready
                self.problem = problem

            def check_readiness(self):
                self.calls += 1
                return termux_repair.RepairReadiness(
                    ready=self.ready,
                    lines=("Custom repair line.",),
                    problem=self.problem,
                    rebuild_available=False,
                )

            def can_rebuild(self):
                return False

        class ReadyTools:
            def prove_ready(self, settings, *, lease=None):
                return termux_media.ToolReadiness(True, ("Media tools: ready.",), "")

            def run(self, *args, **kwargs):
                raise AssertionError("no tool should run")

        base = CleanupSettings(
            log_level="INFO", ffmpeg_path="ffmpeg", disk_warn_gb=10.0,
            disk_stop_gb=2.0, empty_clips="drop", thin_days="keep-going",
            pictureless_day_file="black", stray_day_file="adopt",
            leftover_originals="finish", staging_root="/tmp/staging",
            originals="keep", untrunc_path=None,
        )
        repair = RecordingRepair(False, "the requested repair tool failed its proof")
        report = termux_entry.check_cleanup(
            None, base, tools=ReadyTools(), repair=repair
        )
        assert repair.calls == 1
        assert report.ready is False
        assert report.exit_code == 1
        assert "Custom repair line." in report.lines
        assert "the requested repair tool failed its proof" == report.problem

    def test_default_readiness_reports_disabled_index_rebuild(self):
        from core import termux_entry, termux_media

        class ReadyTools:
            def prove_ready(self, settings, *, lease=None):
                return termux_media.ToolReadiness(True, ("Media tools: ready.",), "")

            def run(self, *args, **kwargs):
                raise AssertionError("no tool should run")

        base = CleanupSettings(
            log_level="INFO", ffmpeg_path="ffmpeg", disk_warn_gb=10.0,
            disk_stop_gb=2.0, empty_clips="drop", thin_days="keep-going",
            pictureless_day_file="black", stray_day_file="adopt",
            leftover_originals="finish", staging_root="/tmp/staging",
            originals="keep", untrunc_path=None,
        )
        report = termux_entry.check_cleanup(None, base, tools=ReadyTools())
        assert report.ready is True
        assert any("Index rebuild: disabled" in line for line in report.lines)

    def test_custom_disposition_hooks_run_around_publication(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        make_clip(day / "Alice" / "Alice_20260105_010203.mp4", seconds=0.4)
        from core import termux_day

        class RecordingDisposition(termux_day.KeepOriginalsDisposition):
            def __init__(self):
                super().__init__()
                self.events = []

            def before_publish(self, context):
                self.events.append(("before", context.person, context.final_path))
                return None

            def after_publish(self, context):
                self.events.append(("after", context.person, context.final_path))
                return super().after_publish(context)

        disposition = RecordingDisposition()
        report = run_day(
            day, settings, admission, disposition=disposition
        )
        assert report.exit_code == 0, report.lines
        assert [event[0] for event in disposition.events] == ["before", "after"]

    def test_termux_run_path_never_imports_the_windows_gate_or_psutil(self):
        code = (
            "import sys\n"
            "sys.path.insert(0, r'%s')\n"
            "from core import termux_entry, termux_day, termux_day\n"
            "from core import cleanup_engine\n"
            "bad = [name for name in ('core.cleanup_gate', 'core.gate_facts', 'psutil') "
            "if name in sys.modules]\n"
            "assert not bad, bad\n"
            "print('ok')\n"
        ) % str(ROOT)
        completed = subprocess.run(
            [sys.executable, "-S", "-c", code],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert completed.returncode == 0, completed.stderr
        assert completed.stdout.strip() == "ok"


class TestRealEntryOutsideInstall:
    def _run_entry(self, tmp_path, home, args, *, script_dir_source=ROOT):
        env = dict(os.environ)
        env["HOME"] = str(home)
        env["USERPROFILE"] = str(home)
        outside = tmp_path / "outside cwd"
        outside.mkdir(exist_ok=True)
        script = (
            "import runpy, sys\n"
            "sys.platform = 'android'\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "sys.argv = ['daily_cleanup.py'] + " + repr(list(args)) + "\n"
            f"runpy.run_path({str(ROOT / 'daily_cleanup.py')!r}, run_name='__main__')\n"
        )
        return subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(outside),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )

    def _write_settings(self, home, settings):
        path = home / ".config" / "tg-ui-automation" / "cleanup.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "LOG_LEVEL": settings.log_level,
                    "STREAMS_FFMPEG_PATH": settings.ffmpeg_path,
                    "CLEANUP_EMPTY_CLIPS": settings.empty_clips,
                    "CLEANUP_THIN_DAYS": settings.thin_days,
                    "CLEANUP_PICTURELESS_DAY_FILE": settings.pictureless_day_file,
                    "CLEANUP_STRAY_DAY_FILE": settings.stray_day_file,
                    "CLEANUP_LEFTOVER_ORIGINALS": settings.leftover_originals,
                    "CLEANUP_STAGING_ROOT": settings.staging_root,
                    "CLEANUP_ORIGINALS": settings.originals,
                }
            ),
            encoding="utf-8",
        )
        return path

    @needs_real_tools
    def test_both_readiness_spellings_from_outside_are_console_only_and_safe(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        self._write_settings(home, settings)
        folder = staging / "Day Folder With Spaces-20260105"
        folder.mkdir()
        sentinel = folder / "notes.txt"
        sentinel.write_text("untouched", encoding="utf-8")
        recording = folder / "recording.mp4"
        recording.write_bytes(b"not a real recording")
        for spelling in ("--check", "--check-cleanup"):
            completed = self._run_entry(
                tmp_path, home, [spelling, str(folder)]
            )
            assert completed.returncode == 0, completed.stderr
            assert "Ready to clean." in completed.stdout
            assert "Index rebuild: disabled" in completed.stdout
            assert sentinel.read_text(encoding="utf-8") == "untouched"
            assert recording.read_bytes() == b"not a real recording"
            assert not (folder / "cleanup-day.txt").exists()
            assert not (
                home / ".local" / "state" / "tg-ui-automation" / "cleanup"
                / "logs"
            ).exists()
            assert sorted(p.name for p in folder.iterdir()) == sorted(
                ["notes.txt", "recording.mp4"]
            )

    @needs_real_tools
    def test_machine_only_readiness_reports_folder_storage_unchecked(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        self._write_settings(home, settings)
        completed = self._run_entry(tmp_path, home, ["--check"])
        assert completed.returncode == 0, completed.stderr
        assert "Folder storage: not checked" in completed.stdout
        assert "Index rebuild: disabled" in completed.stdout
        assert not (home / ".local").exists()

    def test_failed_readiness_leaves_existing_contents_unchanged(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(
            tmp_path, ffmpeg_path="ffmpeg-not-installed-anywhere"
        )
        self._write_settings(home, settings)
        folder = staging / "Day Folder-20260105"
        folder.mkdir()
        sentinel = folder / "keep.txt"
        sentinel.write_text("original", encoding="utf-8")
        completed = self._run_entry(tmp_path, home, ["--check", str(folder)])
        assert completed.returncode == 1
        assert "Not ready to clean" in completed.stdout
        assert sentinel.read_text(encoding="utf-8") == "original"
        assert sorted(p.name for p in folder.iterdir()) == ["keep.txt"]
        assert not (
            home / ".local" / "state" / "tg-ui-automation" / "cleanup" / "logs"
        ).exists()

    def test_bad_input_and_malformed_settings_exit_two(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        self._write_settings(home, settings)
        completed = self._run_entry(tmp_path, home, [])
        assert completed.returncode == 2
        missing = self._run_entry(tmp_path, home, ["--check", str(tmp_path / "missing")])
        assert missing.returncode == 2
        path = home / ".config" / "tg-ui-automation" / "cleanup.json"
        path.write_text(json.dumps({"CLEANUP_GATE": "off"}), encoding="utf-8")
        malformed = self._run_entry(tmp_path, home, ["--check"])
        assert malformed.returncode == 2
        assert "CLEANUP_GATE" in malformed.stderr

    @needs_real_tools
    def test_real_run_from_outside_with_space_folder_completes_and_keeps_originals(self, tmp_path):
        home, staging, day, settings, admission, adapter = make_day(tmp_path)
        self._write_settings(home, settings)
        folder = staging / "Recordings With Spaces-20260105"
        person = folder / "Alice"
        original = make_clip(
            person / "Alice_20260105_010203.mp4", seconds=0.4
        )
        completed = self._run_entry(tmp_path, home, [str(folder)])
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert (folder / "Alice_20260105_010203.mp4").is_file()
        assert Path(original).exists()
        assert (folder / "cleanup-day.txt").is_file()
        assert "Day complete:   yes." in completed.stdout
        logs = list(
            (home / ".local" / "state" / "tg-ui-automation" / "cleanup" / "logs")
            .glob("cleanup-*.log")
        )
        assert len(logs) == 1
        assert folder not in logs[0].parents
