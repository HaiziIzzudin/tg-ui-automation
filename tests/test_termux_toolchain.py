"""Android media toolchain: resolution, proof, local MP4, shape and sound probes."""

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import cleanup_engine, clip_normalizer, termux_toolchain


def _fake_native(path):
    path.write_bytes(b"\x7fELF" + b"\0" * 64)
    path.chmod(stat.S_IRWXU)
    return str(path)


def _fake_mp4(path):
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom")
    return str(path)


class ScriptedRunner:
    """Return scripted results keyed by a substring of the command, or a default."""

    def __init__(self, answers=None, default=None):
        self.answers = answers or []
        self.default = default
        self.commands = []

    def run(self, command, *, lease=None, deadline_seconds=None, watch_progress=False):
        cmd = [str(part) for part in command]
        self.commands.append(cmd)
        for needle, answer in self.answers:
            if needle in " ".join(cmd):
                if callable(answer):
                    return answer(cmd)
                return answer
        if self.default is not None:
            return self.default(cmd) if callable(self.default) else self.default
        return termux_toolchain.ToolResult(return_code=0, output="", problem="")


def _tool_result(code=0, output="", problem=""):
    from core.termux_media import ToolResult

    return ToolResult(return_code=code, output=output, problem=problem)


class TestToolResolution:
    def test_resolves_ffmpeg_and_binds_its_native_ffprobe_sibling(self, tmp_path):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        ffmpeg = _fake_native(bin_dir / "ffmpeg")
        ffprobe = _fake_native(bin_dir / "ffprobe")
        runner = ScriptedRunner(
            answers=[
                ("ffmpeg -hide_banner -version", _tool_result(0, "ffmpeg version 9.1 Copyright")),
                ("ffprobe -hide_banner -version", _tool_result(0, "ffprobe version 9.1 Copyright")),
            ]
        )
        resolution = termux_toolchain.resolve_toolchain(
            str(ffmpeg), runner=runner
        )
        assert resolution.ready is True, resolution
        assert resolution.toolchain.ffmpeg_path == os.path.abspath(str(ffmpeg))
        assert resolution.toolchain.ffprobe_path == os.path.abspath(str(ffprobe))
        assert resolution.toolchain.version == "9.1"

    def test_bare_name_uses_lookup_and_reports_missing_tool_name(self, tmp_path):
        runner = ScriptedRunner()
        resolution = termux_toolchain.resolve_toolchain(
            "ffmpeg-missing", runner=runner, which=lambda _name: None
        )
        assert resolution.ready is False
        assert "ffmpeg-missing" in " ".join(resolution.lines)
        assert resolution.problem

    def test_missing_ffprobe_sibling_is_named_even_when_ffmpeg_runs(self, tmp_path):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        ffmpeg = _fake_native(bin_dir / "ffmpeg")
        runner = ScriptedRunner(
            answers=[
                ("ffmpeg -hide_banner -version", _tool_result(0, "ffmpeg version 9.1")),
            ]
        )
        resolution = termux_toolchain.resolve_toolchain(
            str(ffmpeg), runner=runner
        )
        assert resolution.ready is False
        assert "FFprobe" in " ".join(resolution.lines)
        assert "ffprobe" in " ".join(resolution.lines).casefold()

    def test_missing_tool_prose_does_not_name_a_setting_key(self):
        resolution = termux_toolchain.resolve_toolchain(
            "ffmpeg-missing", runner=ScriptedRunner(), which=lambda _name: None
        )
        assert resolution.ready is False
        text = " ".join(resolution.lines)
        assert "STREAMS_FFMPEG_PATH" not in text
        assert "media tool setting" in text

    def test_version_mismatch_is_reported(self, tmp_path):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        ffmpeg = _fake_native(bin_dir / "ffmpeg")
        _fake_native(bin_dir / "ffprobe")
        runner = ScriptedRunner(
            answers=[
                ("ffmpeg -hide_banner -version", _tool_result(0, "ffmpeg version 9.1")),
                ("ffprobe -hide_banner -version", _tool_result(0, "ffprobe version 8.0")),
            ]
        )
        resolution = termux_toolchain.resolve_toolchain(
            str(ffmpeg), runner=runner
        )
        assert resolution.ready is False
        text = " ".join(resolution.lines)
        assert "9.1" in text and "8.0" in text
        assert "match" in text.casefold()

    def test_launch_failure_or_bad_version_output_is_unusable(self, tmp_path):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        ffmpeg = _fake_native(bin_dir / "ffmpeg")
        _fake_native(bin_dir / "ffprobe")
        runner = ScriptedRunner(
            answers=[
                ("ffmpeg -hide_banner -version", _tool_result(-1, problem="could not start")),
            ]
        )
        resolution = termux_toolchain.resolve_toolchain(
            str(ffmpeg), runner=runner
        )
        assert resolution.ready is False
        assert "FFmpeg" in " ".join(resolution.lines)

    def test_windows_binary_is_not_a_native_termux_tool(self, tmp_path):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        ffmpeg = bin_dir / "ffmpeg.exe"
        ffmpeg.write_bytes(b"MZ" + b"\0" * 64)
        resolution = termux_toolchain.resolve_toolchain(
            str(ffmpeg),
            runner=ScriptedRunner(),
            native_check=lambda _path: False,
        )
        assert resolution.ready is False
        assert "native" in " ".join(resolution.lines).casefold()


class TestLocalMp4AndEncodingPolicy:
    def test_accepts_local_mp4_and_rejects_remote_or_disguised_playlist(self, tmp_path):
        good = _fake_mp4(tmp_path / "clip.mp4")
        assert termux_toolchain.validate_local_mp4(good) == os.path.abspath(good)

        playlist = tmp_path / "radio.mp4"
        playlist.write_text("#EXTM3U\nhttp://example.test/a.mp4\n", encoding="utf-8")
        with pytest.raises(termux_toolchain.InvalidMediaInput):
            termux_toolchain.validate_local_mp4(str(playlist))

        for remote in (
            "http://example.test/a.mp4",
            "https://example.test/a.mp4",
            "rtsp://example.test/a.mp4",
            "concat:http://example.test/a.mp4",
            "pipe:0",
            "file:///tmp/a.mp4",
        ):
            with pytest.raises(termux_toolchain.InvalidMediaInput):
                termux_toolchain.validate_local_mp4(remote)

        wrong_ext = _fake_mp4(tmp_path / "clip.mov")
        with pytest.raises(termux_toolchain.InvalidMediaInput):
            termux_toolchain.validate_local_mp4(wrong_ext)

    def test_concat_list_only_accepts_verified_private_work(self, tmp_path):
        work = tmp_path / "work"
        work.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        a = _fake_mp4(work / "a.mp4")
        b = _fake_mp4(work / "b.mp4")
        alien = _fake_mp4(outside / "alien.mp4")
        good_list = work / "list.txt"
        good_list.write_text(
            "ffconcat version 1.0\n"
            f"file '{a.replace(os.sep, '/')}'\n"
            f"file '{b.replace(os.sep, '/')}'\n",
            encoding="utf-8",
        )
        assert termux_toolchain.validate_concat_list(
            str(good_list), allowed_root=str(work)
        ) == (os.path.abspath(a), os.path.abspath(b))

        bad_list = work / "bad.txt"
        bad_list.write_text(
            "ffconcat version 1.0\n" f"file '{alien}'\n", encoding="utf-8"
        )
        with pytest.raises(termux_toolchain.InvalidMediaInput):
            termux_toolchain.validate_concat_list(
                str(bad_list), allowed_root=str(work)
            )

        directive = work / "directive.txt"
        directive.write_text(
            f"ffconcat version 1.0\nfile '{a}'\noption safe 0\n", encoding="utf-8"
        )
        with pytest.raises(termux_toolchain.InvalidMediaInput):
            termux_toolchain.validate_concat_list(
                str(directive), allowed_root=str(work)
            )

    def test_pinned_encoder_is_software_h264_high_only_with_no_fallback(self, tmp_path):
        encoder = termux_toolchain.PINNED_ENCODER
        assert encoder.name == "libx264"
        args = encoder.video_arguments()
        assert ("-profile:v", "high") == args[-2:]
        assert "-preset" in args and "medium" in args
        assert "-crf" in args and "23" in args

        runner = ScriptedRunner(
            default=_tool_result(0, ""),
        )
        pinned = termux_toolchain.prove_pinned_encoder(
            "ffmpeg", runner
        )
        assert pinned is encoder
        assert len(runner.commands) == 1
        cmd = " ".join(runner.commands[0])
        assert "libx264" in cmd
        assert "libx265" not in cmd and "nvenc" not in cmd

        failing = ScriptedRunner(default=_tool_result(1, "no libx264"))
        with pytest.raises(clip_normalizer.NoEncoderAvailable):
            termux_toolchain.prove_pinned_encoder("ffmpeg", failing)
        assert len(failing.commands) == 1

    def test_android_command_wrappers_pin_h264_and_check_local_mp4(self, tmp_path):
        work = tmp_path / "work"
        work.mkdir()
        source = _fake_mp4(work / "source.mp4")
        output = str(work / "out.mp4")
        media = termux_toolchain.AndroidMedia(
            termux_toolchain.Toolchain("ffmpeg", "ffprobe", "9.1"),
            ScriptedRunner(default=_tool_result(0, "")),
        )
        encoder = media.pinned_encoder()
        assert encoder is termux_toolchain.PINNED_ENCODER

        moment = clip_normalizer.CAPABILITY_CREATION_TIME
        commands = [
            media.normalize_command(source, output, moment),
            media.copy_command(source, output, moment, clip_normalizer.LANDSCAPE),
            media.black_picture_command(source, output, 1.0, moment, clip_normalizer.LANDSCAPE),
        ]
        for command in commands:
            text = " ".join(command)
            assert "libx264" in text
            assert "libx265" not in text
            assert "-c:a" in command and "aac" in command
            assert "-b:a" in command and "192k" in command
            assert "-pix_fmt" in command and "yuv420p" in command

        reencoded = media.single_clip_command(
            source,
            output,
            moment,
            shape=clip_normalizer.PORTRAIT,
            box=clip_normalizer.LANDSCAPE,
        )
        text = " ".join(reencoded)
        assert "libx264" in text and "libx265" not in text
        assert "-c:a" in reencoded and "aac" in reencoded

        copied = media.single_clip_command(
            source,
            output,
            moment,
            shape=clip_normalizer.LANDSCAPE,
            box=clip_normalizer.LANDSCAPE,
        )
        assert "copy" in copied

        with pytest.raises(termux_toolchain.InvalidMediaInput):
            media.normalize_command("http://example.test/a.mp4", output, moment)
        with pytest.raises(termux_toolchain.InvalidMediaInput):
            media.single_clip_command("http://example.test/a.mp4", output, moment)
        with pytest.raises(termux_toolchain.InvalidMediaInput):
            media.copy_command(
                "http://example.test/a.mp4",
                output,
                moment,
                clip_normalizer.LANDSCAPE,
            )


def _real_tools_available():
    return shutil.which("ffmpeg") and shutil.which("ffprobe")


needs_real_tools = pytest.mark.skipif(
    not _real_tools_available(), reason="real ffmpeg and ffprobe are not installed"
)


def _run_ffmpeg(*args):
    completed = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    return completed


def _make_video(path, *, seconds=0.4, audio=True, size="320x180", rate=30):
    args = [
        "-f", "lavfi", "-i", f"testsrc2=s={size}:r={rate}:d={seconds}",
    ]
    if audio:
        args += [
            "-f", "lavfi", "-i",
            f"sine=frequency=440:sample_rate=48000:duration={seconds}",
        ]
    args += [
        "-c:v", "libx264", "-preset", "medium", "-crf", "23",
        "-profile:v", "high", "-pix_fmt", "yuv420p",
    ]
    if audio:
        args += ["-c:a", "aac", "-b:a", "192k"]
    else:
        args += ["-an"]
    args.append(str(path))
    _run_ffmpeg(*args)
    return str(path)


def _make_rotated(source, destination, angle):
    _run_ffmpeg("-display_rotation", str(angle), "-i", str(source), "-c", "copy", str(destination))
    return str(destination)


def _corrupt_audio_packet(path):
    probed = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "a:0",
            "-show_entries", "packet=pos,size", "-of", "csv=p=0", str(path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    lines = [line.strip() for line in probed.stdout.splitlines() if line.strip()]
    pos_text, size_text = lines[len(lines) // 2].split(",")
    pos = int(pos_text)
    size = int(size_text)
    data = bytearray(Path(path).read_bytes())
    for offset in range(pos, min(len(data), pos + size)):
        data[offset] = 0xFF
    Path(path).write_bytes(data)
    return str(path)


def _empty_audio_track(path):
    """Turn a generated Clip's audio sample table to zero while keeping the stream."""
    import struct

    data = bytearray(Path(path).read_bytes())
    positions = []
    index = 0
    while True:
        found = data.find(b"stsz", index)
        if found < 0:
            break
        positions.append(found)
        index = found + 1
    assert len(positions) >= 2
    audio_stsz = positions[-1]
    sample_size_offset = audio_stsz + 8
    sample_count_offset = audio_stsz + 12
    # size/flags at +4..+8, sample_size at +8..+12, sample_count at +12..+16
    struct.pack_into(">I", data, sample_size_offset, 0)
    struct.pack_into(">I", data, sample_count_offset, 0)
    Path(path).write_bytes(data)
    return str(path)


def _make_fragmented(path, *, seconds=0.4):
    _run_ffmpeg(
        "-f", "lavfi", "-i", f"testsrc2=s=320x180:r=30:d={seconds}",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={seconds}",
        "-c:v", "libx264", "-preset", "medium", "-crf", "23",
        "-profile:v", "high", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "empty_moov+frag_keyframe",
        str(path),
    )
    return str(path)


def _real_toolchain():
    resolution = termux_toolchain.resolve_toolchain(
        "ffmpeg", runner=termux_toolchain_runner()
    )
    assert resolution.ready, resolution
    return resolution.toolchain


def termux_toolchain_runner():
    from core import termux_media

    return termux_media.OwnedToolRunner()


@needs_real_tools
class TestRealShapeProbe:
    def test_rotation_90_and_270_are_measured_post_rotation_without_images(self, tmp_path):
        runner = termux_toolchain_runner()
        toolchain = _real_toolchain()
        plain = _make_video(tmp_path / "plain.mp4", audio=False)
        rot90 = _make_rotated(plain, tmp_path / "r90.mp4", 90)
        rot270 = _make_rotated(plain, tmp_path / "r270.mp4", 270)

        assert termux_toolchain.probe_picture_shape(
            toolchain.ffmpeg_path, plain, runner
        ) == clip_normalizer.PictureShape(320, 180)
        assert termux_toolchain.probe_picture_shape(
            toolchain.ffmpeg_path, rot90, runner
        ) == clip_normalizer.PictureShape(180, 320)
        assert termux_toolchain.probe_picture_shape(
            toolchain.ffmpeg_path, rot270, runner
        ) == clip_normalizer.PictureShape(180, 320)
        # No PNG or other picture scratch was written beside the Clips.
        assert sorted(p.name for p in tmp_path.iterdir()) == [
            "plain.mp4", "r270.mp4", "r90.mp4"
        ]

    def test_shape_command_writes_no_picture_and_disables_checksums(self):
        command = termux_toolchain.build_shape_command("ffmpeg", "a.mp4")
        text = " ".join(command)
        assert "showinfo=checksum=0" in text
        assert "image2pipe" not in text and "png" not in text.casefold()
        assert "-f" in command and "null" in command


class TestFakeShapeProbe:
    def test_genuine_unknown_shape_is_none(self, tmp_path):
        source = _fake_mp4(tmp_path / "clip.mp4")
        runner = ScriptedRunner(
            default=_tool_result(0, "[Parsed_showinfo_0] n:0 pts:0 fmt:yuv420p")
        )
        assert termux_toolchain.probe_picture_shape(
            "ffmpeg", source, runner
        ) is None

        runner = ScriptedRunner(default=_tool_result(0, ""))
        assert termux_toolchain.probe_picture_shape(
            "ffmpeg", source, runner
        ) is None

    def test_timeout_or_launch_failure_is_a_machine_fault_not_unknown(self, tmp_path):
        source = _fake_mp4(tmp_path / "clip.mp4")
        for problem in ("the media tool did not finish in time", "could not start"):
            runner = ScriptedRunner(
                default=_tool_result(-1, problem=problem)
            )
            with pytest.raises(termux_toolchain.MediaToolFault):
                termux_toolchain.probe_picture_shape("ffmpeg", source, runner)

    def test_showinfo_parser_reads_only_dimensions(self):
        line = (
            "[Parsed_showinfo_0 @ 0] n:0 pts:0 fmt:yuv420p "
            "s:720x1280 i:P iskey:1"
        )
        assert termux_toolchain.parse_showinfo_shape(line) == (
            clip_normalizer.PictureShape(720, 1280)
        )


@needs_real_tools
class TestRealAudioCases:
    def test_healthy_stream_decodes_strictly_to_its_end(self, tmp_path):
        runner = termux_toolchain_runner()
        toolchain = _real_toolchain()
        clip = _make_video(tmp_path / "healthy.mp4", seconds=0.4)
        facts = termux_toolchain.probe_audio(
            toolchain.ffmpeg_path, toolchain.ffprobe_path, clip, runner
        )
        assert facts.case == termux_toolchain.AUDIO_HEALTHY
        assert facts.has_stream and facts.strict_decode
        assert 0.3 <= facts.seconds <= 0.5
        assert facts.as_reading().usable

    def test_absent_stream_is_proved_without_running_a_decode(self, tmp_path):
        runner = termux_toolchain_runner()
        toolchain = _real_toolchain()
        clip = _make_video(tmp_path / "silent.mp4", audio=False)
        facts = termux_toolchain.probe_audio(
            toolchain.ffmpeg_path, toolchain.ffprobe_path, clip, runner
        )
        assert facts.case == termux_toolchain.AUDIO_ABSENT
        assert facts.has_stream is False
        assert facts.as_reading().needs_silence

    def test_present_but_empty_audio_stream_needs_silence_not_corruption(self, tmp_path):
        runner = termux_toolchain_runner()
        toolchain = _real_toolchain()
        clip = _empty_audio_track(
            _make_video(tmp_path / "empty-track.mp4", seconds=0.4)
        )
        facts = termux_toolchain.probe_audio(
            toolchain.ffmpeg_path, toolchain.ffprobe_path, clip, runner
        )
        assert facts.case == termux_toolchain.AUDIO_EMPTY
        assert facts.has_stream is True
        assert facts.strict_decode is True
        assert facts.seconds == 0.0
        assert facts.needs_silence is True
        assert facts.as_reading().needs_silence is True

    def test_corrupt_aac_fails_the_strict_decode(self, tmp_path):
        runner = termux_toolchain_runner()
        toolchain = _real_toolchain()
        clip = _corrupt_audio_packet(
            _make_video(tmp_path / "corrupt.mp4", seconds=0.4)
        )
        facts = termux_toolchain.probe_audio(
            toolchain.ffmpeg_path, toolchain.ffprobe_path, clip, runner
        )
        assert facts.case == termux_toolchain.AUDIO_CORRUPT
        assert facts.has_stream is True
        assert facts.strict_decode is False
        assert facts.as_reading().broken

    def test_measure_clip_reports_frames_shape_sound_without_image_files(self, tmp_path):
        runner = termux_toolchain_runner()
        toolchain = _real_toolchain()
        clip = _make_video(tmp_path / "clip.mp4", seconds=0.4)
        measured = termux_toolchain.measure_clip(
            toolchain.ffmpeg_path, toolchain.ffprobe_path, clip, runner
        )
        assert measured is not None
        assert measured.frames >= 10
        assert measured.seconds > 0.3
        assert measured.converted_frames is not None
        assert measured.shape == clip_normalizer.PictureShape(320, 180)
        assert measured.audio.usable
        facts = measured.as_decoded_facts()
        assert facts.has_usable_sound is True
        assert facts.sound_needs_fill is False


class TestFakeAudioCases:
    def _source(self, tmp_path):
        return _fake_mp4(tmp_path / "clip.mp4")

    def test_present_but_empty_stream_is_filled_only_after_stream_evidence(self, tmp_path):
        source = self._source(tmp_path)
        runner = ScriptedRunner(
            answers=[
                ("-select_streams a", _tool_result(0, '{"streams":[{"index":1,"codec_type":"audio"}]}')),
                ("-xerror", _tool_result(0, "frame=0\nout_time_us=N/A\n")),
            ]
        )
        facts = termux_toolchain.probe_audio("ffmpeg", "ffprobe", source, runner)
        assert facts.case == termux_toolchain.AUDIO_EMPTY
        assert facts.has_stream is True
        assert facts.strict_decode is True
        assert facts.needs_silence is True
        assert facts.as_reading().needs_silence is True
        assert any("-xerror" in " ".join(cmd) for cmd in runner.commands)

    def test_corrupt_is_classified_by_strict_failure_not_specific_exit_code(self, tmp_path):
        source = self._source(tmp_path)
        runner = ScriptedRunner(
            answers=[
                ("-select_streams a", _tool_result(0, '{"streams":[{"index":1,"codec_type":"audio"}]}')),
                ("-xerror", _tool_result(123, "out_time_us=500000\nerror decoding\n")),
            ]
        )
        facts = termux_toolchain.probe_audio("ffmpeg", "ffprobe", source, runner)
        assert facts.case == termux_toolchain.AUDIO_CORRUPT
        assert facts.seconds == 0.5
        assert facts.broken is True

    def test_absent_is_classified_by_stream_evidence_even_if_decode_would_fail(self, tmp_path):
        source = self._source(tmp_path)
        runner = ScriptedRunner(
            answers=[
                ("-select_streams a", _tool_result(0, '{"streams":[]}')),
                ("-xerror", _tool_result(69, "no audio\n")),
            ]
        )
        facts = termux_toolchain.probe_audio("ffmpeg", "ffprobe", source, runner)
        assert facts.case == termux_toolchain.AUDIO_ABSENT
        assert facts.has_stream is False
        assert len(runner.commands) == 1

    def test_tool_timeout_never_becomes_a_sound_verdict(self, tmp_path):
        source = self._source(tmp_path)
        runner = ScriptedRunner(
            default=_tool_result(-1, problem="the media tool did not finish in time")
        )
        with pytest.raises(termux_toolchain.MediaToolFault):
            termux_toolchain.probe_audio("ffmpeg", "ffprobe", source, runner)
        runner = ScriptedRunner(
            answers=[
                ("-select_streams a", _tool_result(0, '{"streams":[{"index":1,"codec_type":"audio"}]}')),
                ("-xerror", _tool_result(-1, problem="the media tool did not finish in time")),
            ]
        )
        with pytest.raises(termux_toolchain.MediaToolFault):
            termux_toolchain.probe_audio("ffmpeg", "ffprobe", source, runner)

    def test_unreadable_media_bytes_are_damage_not_a_machine_fault(self, tmp_path):
        source = self._source(tmp_path)
        damaged = ScriptedRunner(
            answers=[
                (
                    "-select_streams a",
                    _tool_result(1, "moov atom not found\nInvalid data found"),
                )
            ]
        )
        facts = termux_toolchain.probe_audio(
            "ffmpeg", "ffprobe", source, damaged
        )
        assert facts.case == termux_toolchain.AUDIO_CORRUPT
        assert facts.as_reading().broken
        permission = ScriptedRunner(
            answers=[
                (
                    "-select_streams a",
                    _tool_result(1, "Permission denied"),
                )
            ]
        )
        with pytest.raises(termux_toolchain.MediaToolFault):
            termux_toolchain.probe_audio("ffmpeg", "ffprobe", source, permission)

    def test_present_stream_that_decodes_zero_seconds_is_empty_not_corrupt(self, tmp_path):
        source = self._source(tmp_path)
        runner = ScriptedRunner(
            answers=[
                ("-select_streams a", _tool_result(0, '{"streams":[{"index":1,"codec_type":"audio"}]}')),
                ("-xerror", _tool_result(0, "progress=end\n")),
            ]
        )
        facts = termux_toolchain.probe_audio("ffmpeg", "ffprobe", source, runner)
        assert facts.case == termux_toolchain.AUDIO_EMPTY
        assert facts.needs_silence is True


@needs_real_tools
class TestSegmentedMp4AndMachineFaults:
    def test_fragmented_mp4_without_header_duration_still_measures_by_evidence(self, tmp_path):
        runner = termux_toolchain_runner()
        toolchain = _real_toolchain()
        clip = _make_fragmented(tmp_path / "fragmented.mp4")
        measured = termux_toolchain.measure_clip(
            toolchain.ffmpeg_path, toolchain.ffprobe_path, clip, runner
        )
        assert measured is not None
        assert measured.frames > 0
        assert measured.seconds > 0.0
        assert measured.audio.usable
        assert measured.shape is not None

    def test_missing_header_duration_alone_is_not_a_loss_or_success_verdict(self):
        header = cleanup_engine.parse_source_header(
            "format|start_time=0.000000\n"
            "stream|index=0|codec_type=video|time_base=1/15360|start_pts=0|duration_ts=6144\n"
        )
        video_packets = cleanup_engine.parse_source_packets(
            "\n".join(
                f"packet|pts={i * 512}|duration=512" for i in range(6)
            )
        )
        timing = termux_toolchain.build_timing_evidence(
            header, video_packets, None, allow_missing_declaration=True
        )
        assert timing.usable is True
        assert timing.declared > 0
        # The default Windows rule still refuses a missing declaration.
        from core import cleanup_checks

        refused = cleanup_checks.build_source_timing(header, video_packets, None)
        assert refused.usable is False
        assert "span" in refused.problem

    def test_missing_tool_never_authorizes_a_clip_verdict(self, tmp_path):
        source = _fake_mp4(tmp_path / "clip.mp4")
        runner = ScriptedRunner(
            default=_tool_result(-1, problem="the media tool did not finish in time")
        )
        with pytest.raises(termux_toolchain.MediaToolFault):
            termux_toolchain.measure_clip("ffmpeg", "ffprobe", source, runner)


@needs_real_tools
class TestReadinessProof:
    def test_real_toolchain_is_proved_on_generated_media_and_scratch_is_removed(self, tmp_path):
        runner = termux_toolchain_runner()
        proven = termux_toolchain.prove_readiness(
            "ffmpeg", runner=runner, scratch_parent=str(tmp_path)
        )
        assert proven.ready is True, proven
        text = " ".join(proven.lines)
        assert str(proven.toolchain.ffmpeg_path) in text
        assert str(proven.toolchain.ffprobe_path) in text
        assert proven.toolchain.version in text
        assert "no recording was scanned" in text.casefold()
        assert list(tmp_path.iterdir()) == []

    def test_scratch_removal_failure_is_reported_with_path(self, tmp_path, monkeypatch):
        runner = termux_toolchain_runner()
        captured = []
        original = termux_toolchain.shutil.rmtree

        def refuse(path, *args, **kwargs):
            captured.append(path)
            raise OSError("busy")

        monkeypatch.setattr(termux_toolchain.shutil, "rmtree", refuse)
        try:
            proven = termux_toolchain.prove_readiness(
                "ffmpeg", runner=runner, scratch_parent=str(tmp_path)
            )
        finally:
            for path in captured:
                original(path, ignore_errors=True)
        assert proven.ready is False
        assert captured
        assert captured[0] in " ".join(proven.lines)

    def test_missing_ffmpeg_names_it_in_readiness(self, tmp_path):
        proven = termux_toolchain.prove_readiness(
            "ffmpeg-missing",
            runner=ScriptedRunner(),
            scratch_parent=str(tmp_path),
            which=lambda _name: None,
        )
        assert proven.ready is False
        assert "ffmpeg-missing" in " ".join(proven.lines)

    def test_failed_pinned_encoder_fails_readiness(self, tmp_path):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        ffmpeg = _fake_native(bin_dir / "ffmpeg")
        _fake_native(bin_dir / "ffprobe")
        runner = ScriptedRunner(
            answers=[
                ("ffmpeg -hide_banner -version", _tool_result(0, "ffmpeg version 9.1")),
                ("ffprobe -hide_banner -version", _tool_result(0, "ffprobe version 9.1")),
                ("libx264", _tool_result(1, "encoder failed")),
            ]
        )
        proven = termux_toolchain.prove_readiness(
            str(ffmpeg),
            runner=runner,
            scratch_parent=str(tmp_path),
            native_check=lambda _path: True,
        )
        assert proven.ready is False
        assert "H.264" in " ".join(proven.lines)
        assert "libx265" not in " ".join(" ".join(cmd) for cmd in runner.commands)

    def test_generated_encode_failure_fails_readiness(self, tmp_path):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        ffmpeg = _fake_native(bin_dir / "ffmpeg")
        _fake_native(bin_dir / "ffprobe")
        runner = ScriptedRunner(
            answers=[
                ("ffmpeg -hide_banner -version", _tool_result(0, "ffmpeg version 9.1")),
                ("ffprobe -hide_banner -version", _tool_result(0, "ffprobe version 9.1")),
                ("libx264", _tool_result(0, "")),
                ("-metadata", _tool_result(1, "encode failed")),
            ]
        )
        proven = termux_toolchain.prove_readiness(
            str(ffmpeg),
            runner=runner,
            scratch_parent=str(tmp_path),
            native_check=lambda _path: True,
        )
        assert proven.ready is False
        assert "software H.264" in " ".join(proven.lines)

