"""Ticket 06: complete bounded Cleanup capture for the remaining routes.

These tests drive the real default runner routes (encoder availability,
single-clip re-encode building, index-rebuild availability and the shipped
pair, and the ladder's rebuild) through fake processes or controlled child
programs. No test here accepts a full-text capture fallback on a default
Cleanup path.
"""
import datetime
import logging
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from core import bounded_capture
from core import cleanup_checks
from core import cleanup_engine
from core import clip_normalizer
from core import index_rebuild
from core import test_seam
from core import tool_watchdog


class FakeStream:
    def __init__(self, chunks, error=None):
        self.chunks = list(chunks)
        self.error = error
        self.closed = False

    def read(self, size=-1):
        if self.chunks:
            return self.chunks.pop(0)
        if self.error is not None:
            raise self.error
        return b""

    def read1(self, size=-1):
        return self.read(size)

    def close(self):
        self.closed = True


class FakeProcess:
    def __init__(self, chunks=(), return_code=0, error=None, on_wait=None):
        self.stdout = FakeStream(chunks, error=error)
        self.return_code = return_code
        self.terminated = False
        self.killed = False
        self.waited = False

    def wait(self, timeout=None):
        self.waited = True
        return self.return_code

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


@pytest.fixture(autouse=True)
def fresh_encoder_cache():
    clip_normalizer.reset_encoder_cache()
    yield
    clip_normalizer.reset_encoder_cache()


def forbid_full_capture(monkeypatch):
    def forbidden(command):
        raise AssertionError("the full-text capture runner was used")

    monkeypatch.setattr(test_seam, "run_legacy_command", forbidden)


# ---------------------------------------------------------------------------
# Encoder availability and the single-Clip re-encode builder
# ---------------------------------------------------------------------------


def test_default_encoder_probe_uses_bounded_capture(monkeypatch):
    forbid_full_capture(monkeypatch)
    spawned = []

    def spawn(command):
        spawned.append(list(command))
        return FakeProcess([b"encoder ok\n"], return_code=0)

    monkeypatch.setattr(bounded_capture, "_start_process", spawn)

    assert clip_normalizer.probe_encoder(
        "ffmpeg", clip_normalizer.ENCODER_LADDER[0]
    ) is True
    assert len(spawned) == 1


def test_default_encoder_probe_rejects_incomplete_feed(monkeypatch):
    forbid_full_capture(monkeypatch)

    def spawn(command):
        return FakeProcess(
            [b"looks fine\n"], return_code=0, error=OSError("probe pipe broke")
        )

    monkeypatch.setattr(bounded_capture, "_start_process", spawn)

    assert clip_normalizer.probe_encoder(
        "ffmpeg", clip_normalizer.ENCODER_LADDER[0]
    ) is False


def test_default_encoder_probe_failure_log_stays_bounded(monkeypatch, caplog):
    forbid_full_capture(monkeypatch)

    def spawn(command):
        return FakeProcess(
            [b"fatal: " + b"z" * 300_000 + b"\n"], return_code=1
        )

    monkeypatch.setattr(bounded_capture, "_start_process", spawn)
    with caplog.at_level(logging.DEBUG, logger="core.clip_normalizer"):
        assert clip_normalizer.probe_encoder(
            "ffmpeg", clip_normalizer.ENCODER_LADDER[0]
        ) is False
    said = " ".join(record.getMessage() for record in caplog.records)
    assert bounded_capture.TRUNCATION_MARKER in said
    assert len(said) <= bounded_capture.MAX_DIAGNOSTIC_TEXT_CHARS + 500


def test_default_choose_encoder_uses_bounded_capture(monkeypatch):
    forbid_full_capture(monkeypatch)
    spawned = []

    def spawn(command):
        spawned.append(list(command))
        if clip_normalizer.H265_LADDER[0].name in command:
            return FakeProcess([b"no\n"], return_code=1)
        return FakeProcess([b"ok\n"], return_code=0)

    monkeypatch.setattr(bounded_capture, "_start_process", spawn)

    chosen = clip_normalizer.choose_encoder("ffmpeg")

    assert chosen is clip_normalizer.ENCODER_LADDER[1]
    assert len(spawned) == 2


def test_default_single_clip_reencode_builder_probes_bounded(monkeypatch):
    forbid_full_capture(monkeypatch)
    spawned = []

    def spawn(command):
        spawned.append(list(command))
        return FakeProcess([b"ok\n"], return_code=0)

    monkeypatch.setattr(bounded_capture, "_start_process", spawn)
    command = clip_normalizer.build_single_clip_command(
        "in.mp4",
        "out.mp4",
        datetime.datetime(2024, 1, 5, 4, 0, 0),
        shape=clip_normalizer.PictureShape(960, 1280),
        box=clip_normalizer.PORTRAIT,
    )
    assert len(spawned) == 1
    assert clip_normalizer.ENCODER_LADDER[0].name in command


# ---------------------------------------------------------------------------
# Index-rebuild availability, shipped-pair proof and one rebuild
# ---------------------------------------------------------------------------


class ControlledPair:
    """A fake untrunc and video tool behind the real bounded process boundary."""

    def __init__(
        self,
        *,
        writes=True,
        rebuilt_seconds=2.0,
        reference_seconds=2.0,
        rebuilt_damaged=False,
        reference_damaged=False,
        rebuild_status=0,
        rebuild_output=b"Info: saving the fixed file\n",
        rebuild_error=None,
    ):
        self.writes = writes
        self.rebuilt_seconds = rebuilt_seconds
        self.reference_seconds = reference_seconds
        self.rebuilt_damaged = rebuilt_damaged
        self.reference_damaged = reference_damaged
        self.rebuild_status = rebuild_status
        self.rebuild_output = rebuild_output
        self.rebuild_error = rebuild_error
        self.commands = []
        self.destinations = []
        self.rebuilt_paths = set()

    def spawn(self, command):
        command = list(command)
        self.commands.append(command)
        if "-dst" in command:
            destination = command[command.index("-dst") + 1]
            self.destinations.append(destination)
            if self.writes:
                Path(destination).write_bytes(b"rebuilt picture")
                self.rebuilt_paths.add(str(Path(destination).resolve()))
            return FakeProcess(
                [self.rebuild_output],
                return_code=self.rebuild_status,
                error=self.rebuild_error,
            )
        source = command[command.index("-i") + 1]
        resolved = str(Path(source).resolve())
        if resolved in self.rebuilt_paths:
            frames = int(round(self.rebuilt_seconds * 30))
            seconds = self.rebuilt_seconds
            damaged = self.rebuilt_damaged
        elif os.path.basename(source) == index_rebuild.TEST_REFERENCE_NAME:
            frames = int(round(self.reference_seconds * 30))
            seconds = self.reference_seconds
            damaged = self.reference_damaged
        else:
            return FakeProcess([b"cannot open the input\n"], return_code=1)
        status = 69 if damaged else 0
        if "-vn" in command:
            return FakeProcess(
                [f"out_time_us={int(seconds * 1_000_000)}\n".encode()],
                return_code=status,
            )
        report = (
            b"  Stream #0:0[0x1](und): Video: h264 (High), yuv420p, "
            b"1280x720, 30 fps\n"
            + f"frame={frames}\nout_time_us={int(seconds * 1_000_000)}\n"
            .encode()
        )
        return FakeProcess([report], return_code=status)


def spy_bounded_outcomes(monkeypatch):
    outcomes = []
    original = bounded_capture.run_bounded_command

    def spy(command, reducer=None, **kwargs):
        outcome = original(command, reducer=reducer, **kwargs)
        outcomes.append(outcome)
        return outcome

    monkeypatch.setattr(bounded_capture, "run_bounded_command", spy)
    return outcomes


def assert_bounded_stats(outcome):
    assert outcome.stats.max_chunk_bytes <= bounded_capture.MAX_CHUNK_BYTES
    assert outcome.stats.max_record_chars <= bounded_capture.MAX_RECORD_CHARS
    assert outcome.stats.max_record_bytes <= bounded_capture.MAX_RECORD_BYTES
    assert (
        outcome.stats.peak_retained_bytes
        <= bounded_capture.MAX_PEAK_RETAINED_BYTES
    )
    assert len(outcome.diagnostic) <= bounded_capture.MAX_DIAGNOSTIC_TEXT_CHARS


def assert_bounded(outcome):
    assert outcome.feed_complete is True
    assert_bounded_stats(outcome)


def test_default_check_test_pair_uses_bounded_capture_and_both_proof_stages(
    tmp_path, monkeypatch
):
    forbid_full_capture(monkeypatch)
    tool_path = tmp_path / "untrunc.exe"
    tool_path.write_bytes(b"fake program")
    pair = ControlledPair()
    monkeypatch.setattr(bounded_capture, "_start_process", pair.spawn)
    outcomes = spy_bounded_outcomes(monkeypatch)
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    stranger = work_dir / "stranger.txt"
    stranger.write_text("keep", encoding="utf-8")

    check = index_rebuild.check_test_pair(
        str(tool_path), work_dir=str(work_dir)
    )

    assert check.ready is True, check.line()
    assert check.found is True
    assert len(pair.destinations) == 1
    assert not os.path.exists(pair.destinations[0])
    assert list(work_dir.iterdir()) == [stranger]
    # The rebuild is drained bounded, and both the rebuilt file and the
    # reference are then decoded through the same bounded measurement route.
    rebuild_outcomes = [
        outcome
        for outcome, command in zip(outcomes, pair.commands)
        if "-dst" in command
    ]
    assert rebuild_outcomes
    assert_bounded(rebuild_outcomes[0])
    assert len(outcomes) >= 1 + 2 * 3
    assert any("-dst" in command for command in pair.commands)
    assert sum("-dst" in command for command in pair.commands) == 1


def test_default_check_test_pair_missing_found_unstartable_and_no_output(
    tmp_path, monkeypatch
):
    forbid_full_capture(monkeypatch)
    spawned = []

    def spawn(command):
        spawned.append(list(command))
        raise OSError("the program could not be started")

    monkeypatch.setattr(bounded_capture, "_start_process", spawn)
    missing = str(tmp_path / "missing-untrunc.exe")
    absent = index_rebuild.check_test_pair(missing, video_tool="ffmpeg")
    assert absent.found is False and absent.ready is False
    assert spawned == []

    present = tmp_path / "untrunc.exe"
    present.write_bytes(b"not a real program")
    unstartable = index_rebuild.check_test_pair(
        str(present), video_tool="ffmpeg"
    )
    assert unstartable.found is True and unstartable.ready is False
    assert len(spawned) == 1

    def writes_nothing(command):
        return FakeProcess([b"ran but wrote nothing\n"], return_code=0)

    monkeypatch.setattr(bounded_capture, "_start_process", writes_nothing)
    empty = index_rebuild.check_test_pair(str(present), video_tool="ffmpeg")
    assert empty.found is True and empty.ready is False


def test_default_check_test_pair_noisy_failure_is_bounded(
    tmp_path, monkeypatch
):
    forbid_full_capture(monkeypatch)
    tool_path = tmp_path / "untrunc.exe"
    tool_path.write_bytes(b"fake program")
    pair = ControlledPair(
        writes=False,
        rebuild_status=1,
        rebuild_output=b"fatal: " + b"q" * 300_000 + b"\n",
    )
    monkeypatch.setattr(bounded_capture, "_start_process", pair.spawn)
    outcomes = spy_bounded_outcomes(monkeypatch)

    check = index_rebuild.check_test_pair(
        str(tool_path), video_tool="ffmpeg"
    )

    assert check.found is True and check.ready is False
    assert len(outcomes) == 1
    assert_bounded(outcomes[0])
    assert outcomes[0].diagnostic_truncated is True
    assert bounded_capture.TRUNCATION_MARKER in outcomes[0].diagnostic


def test_default_check_test_pair_noisy_successful_rebuild_is_bounded(
    tmp_path, monkeypatch
):
    forbid_full_capture(monkeypatch)
    tool_path = tmp_path / "untrunc.exe"
    tool_path.write_bytes(b"fake program")
    pair = ControlledPair(
        rebuild_output=b"start\n" + b"r" * 400_000 + b"\nInfo: saved\n"
    )
    monkeypatch.setattr(bounded_capture, "_start_process", pair.spawn)
    outcomes = spy_bounded_outcomes(monkeypatch)

    check = index_rebuild.check_test_pair(
        str(tool_path), video_tool="ffmpeg"
    )

    assert check.ready is True
    rebuild = outcomes[0]
    assert_bounded(rebuild)
    assert rebuild.diagnostic_truncated is True
    assert bounded_capture.TRUNCATION_MARKER in rebuild.diagnostic


@pytest.mark.parametrize(
    "pair_kwargs",
    [
        {"rebuilt_damaged": True},
        {"rebuilt_seconds": 10.0},
        {"reference_seconds": 10.0},
    ],
)
def test_default_check_test_pair_still_requires_independent_decode_proof(
    tmp_path, monkeypatch, pair_kwargs
):
    forbid_full_capture(monkeypatch)
    tool_path = tmp_path / "untrunc.exe"
    tool_path.write_bytes(b"fake program")
    pair = ControlledPair(**pair_kwargs)
    monkeypatch.setattr(bounded_capture, "_start_process", pair.spawn)

    check = index_rebuild.check_test_pair(
        str(tool_path), video_tool="ffmpeg"
    )

    assert check.found is True and check.ready is False


def test_default_check_test_pair_incomplete_feed_is_not_ready(
    tmp_path, monkeypatch
):
    forbid_full_capture(monkeypatch)
    tool_path = tmp_path / "untrunc.exe"
    tool_path.write_bytes(b"fake program")
    pair = ControlledPair(
        rebuild_output=b"Info: saving the fixed file\n",
        rebuild_error=OSError("output pipe broke"),
    )
    monkeypatch.setattr(bounded_capture, "_start_process", pair.spawn)

    check = index_rebuild.check_test_pair(
        str(tool_path), video_tool="ffmpeg"
    )

    assert check.found is True and check.ready is False
    assert pair.writes is True


def test_default_check_test_pair_video_read_failure_is_not_ready(
    tmp_path, monkeypatch
):
    forbid_full_capture(monkeypatch)
    tool_path = tmp_path / "untrunc.exe"
    tool_path.write_bytes(b"fake program")
    pair = ControlledPair()
    original_spawn = pair.spawn

    def spawn(command):
        process = original_spawn(command)
        if "-i" in command:
            process.stdout.error = OSError("decode pipe broke")
        return process

    monkeypatch.setattr(bounded_capture, "_start_process", spawn)

    check = index_rebuild.check_test_pair(
        str(tool_path), video_tool="ffmpeg"
    )

    assert check.found is True and check.ready is False


def test_check_test_pair_does_not_swallow_tool_went_silent(tmp_path, monkeypatch):
    forbid_full_capture(monkeypatch)
    tool_path = tmp_path / "untrunc.exe"
    tool_path.write_bytes(b"fake program")
    pair = ControlledPair()
    monkeypatch.setattr(bounded_capture, "_start_process", pair.spawn)

    def went_silent(*args, **kwargs):
        raise tool_watchdog.ToolWentSilent()

    monkeypatch.setattr(cleanup_checks, "measure_file", went_silent)
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    stranger = work_dir / "stranger.txt"
    stranger.write_text("keep", encoding="utf-8")

    with pytest.raises(tool_watchdog.ToolWentSilent):
        index_rebuild.check_test_pair(str(tool_path), work_dir=str(work_dir))

    # Owned scratch is still removed; unrelated files stay.
    assert not os.path.exists(pair.destinations[0])
    assert list(work_dir.iterdir()) == [stranger]


def test_check_test_pair_treats_unavailable_or_unreadable_proof_as_not_ready(
    tmp_path, monkeypatch
):
    forbid_full_capture(monkeypatch)
    tool_path = tmp_path / "untrunc.exe"
    tool_path.write_bytes(b"fake program")
    pair = ControlledPair()
    monkeypatch.setattr(bounded_capture, "_start_process", pair.spawn)

    def unavailable(*args, **kwargs):
        raise cleanup_engine.EvidenceUnavailable("feed was incomplete")

    monkeypatch.setattr(cleanup_checks, "measure_file", unavailable)
    check = index_rebuild.check_test_pair(str(tool_path), video_tool="ffmpeg")

    assert check.found is True
    assert check.ready is False


def test_default_rebuild_reports_missing_unstartable_empty_and_valid(
    tmp_path, monkeypatch
):
    forbid_full_capture(monkeypatch)
    reference = tmp_path / "healthy.mp4"
    broken = tmp_path / "broken.mp4"
    reference.write_bytes(b"healthy")
    broken.write_bytes(b"broken")
    output = tmp_path / "fixed.mp4"
    program = tmp_path / "untrunc.exe"
    program.write_bytes(b"fake program")

    missing = index_rebuild.rebuild(
        str(reference), str(broken), str(output),
        tool_path=str(tmp_path / "gone.exe"),
    )
    assert missing.started is False and missing.wrote is False

    def refuses(command):
        raise OSError("program vanished")

    monkeypatch.setattr(bounded_capture, "_start_process", refuses)
    unstartable = index_rebuild.rebuild(
        str(reference), str(broken), str(output), tool_path=str(program)
    )
    assert unstartable.started is False and unstartable.wrote is False

    pair = ControlledPair(writes=False, rebuild_status=1)
    monkeypatch.setattr(bounded_capture, "_start_process", pair.spawn)
    empty = index_rebuild.rebuild(
        str(reference), str(broken), str(output), tool_path=str(program)
    )
    assert empty.started is True and empty.wrote is False
    assert not output.exists()

    # A nonzero exit that wrote a result is still only an attempt: the ladder's
    # independent decode proof decides whether the file is usable.
    pair = ControlledPair(writes=True, rebuild_status=7)
    monkeypatch.setattr(bounded_capture, "_start_process", pair.spawn)
    wrote = index_rebuild.rebuild(
        str(reference), str(broken), str(output), tool_path=str(program)
    )
    assert wrote.started is True and wrote.wrote is True
    assert output.is_file()


def test_default_rebuild_does_not_accept_incomplete_feed_as_written(
    tmp_path, monkeypatch
):
    forbid_full_capture(monkeypatch)
    reference = tmp_path / "healthy.mp4"
    broken = tmp_path / "broken.mp4"
    output = tmp_path / "fixed.mp4"
    reference.write_bytes(b"healthy")
    broken.write_bytes(b"broken")
    program = tmp_path / "untrunc.exe"
    program.write_bytes(b"fake program")
    pair = ControlledPair(
        writes=True,
        rebuild_status=0,
        rebuild_output=b"Info: saving\n",
        rebuild_error=OSError("output pipe broke"),
    )
    monkeypatch.setattr(bounded_capture, "_start_process", pair.spawn)
    outcomes = spy_bounded_outcomes(monkeypatch)

    attempt = index_rebuild.rebuild(
        str(reference), str(broken), str(output), tool_path=str(program)
    )

    assert attempt.started is True
    assert attempt.wrote is False
    assert output.is_file()
    assert len(outcomes) == 1
    assert outcomes[0].feed_complete is False
    assert_bounded_stats(outcomes[0])


def test_default_rebuild_noisy_output_is_bounded(tmp_path, monkeypatch):
    forbid_full_capture(monkeypatch)
    reference = tmp_path / "healthy.mp4"
    broken = tmp_path / "broken.mp4"
    output = tmp_path / "fixed.mp4"
    reference.write_bytes(b"healthy")
    broken.write_bytes(b"broken")
    program = tmp_path / "untrunc.exe"
    program.write_bytes(b"fake program")
    pair = ControlledPair(
        writes=True,
        rebuild_output=b"x" * 500_000 + b"\n",
    )
    monkeypatch.setattr(bounded_capture, "_start_process", pair.spawn)
    outcomes = spy_bounded_outcomes(monkeypatch)

    attempt = index_rebuild.rebuild(
        str(reference), str(broken), str(output), tool_path=str(program)
    )

    assert attempt.started is True and attempt.wrote is True
    assert len(outcomes) == 1
    assert_bounded(outcomes[0])
    assert outcomes[0].diagnostic_truncated is True
    assert (
        outcomes[0].stats.peak_retained_bytes
        <= bounded_capture.MAX_PEAK_RETAINED_BYTES
    )


# ---------------------------------------------------------------------------
# Default startup and the ladder's rebuild through the default Cleanup engine
# ---------------------------------------------------------------------------


def test_default_engine_index_check_uses_bounded_capture(
    tmp_path, monkeypatch
):
    forbid_full_capture(monkeypatch)
    day_folder = tmp_path / "Clips-20260105"
    day_folder.mkdir()
    program = tmp_path / "untrunc.exe"
    program.write_bytes(b"fake program")
    pair = ControlledPair()
    monkeypatch.setattr(bounded_capture, "_start_process", pair.spawn)
    outcomes = spy_bounded_outcomes(monkeypatch)

    class ReadyCapability:
        ready = True
        identity = "ffmpeg test build"
        encoder = None
        reason = "the recording tool is ready."

    engine = cleanup_engine.DayCleanup(
        str(day_folder),
        tool_path="ffmpeg",
        untrunc_path=str(program),
        capability_probe=lambda: ReadyCapability(),
        recycle=lambda path: None,
        recycle_probe=lambda: None,
        free_space_bytes=lambda folder: 10 ** 13,
        clock=lambda: 0.0,
        sleep=lambda seconds: None,
        growth_check_seconds=0.0,
    )

    readiness = engine.check_readiness()

    assert readiness.ready is True, readiness.lines
    assert any(line.startswith("Index rebuild tool: ready.") for line in readiness.lines)
    assert len(pair.destinations) == 1
    assert not os.path.exists(pair.destinations[0])
    assert len(outcomes) >= 1 + 2 * 3
    for outcome in outcomes:
        assert_bounded(outcome)


def test_default_ladder_rebuild_runs_through_bounded_capture(
    tmp_path, monkeypatch
):
    import test_cleanup_engine as engine_tests
    from test_bounded_cleanup import fake_spawn_for

    forbid_full_capture(monkeypatch)
    day_folder = tmp_path / engine_tests.DAY_FOLDER_NAME
    day_folder.mkdir()
    alif = day_folder / "Alif"
    alif.mkdir()
    tool = engine_tests.FakeRecordingTool()
    broken = engine_tests.write_clip(
        alif, "Alif_260105_233000.mp4", tool, frames=300, seconds=10.0
    )
    reference = engine_tests.write_clip(
        alif, "Alif_260105_225000.mp4", tool, frames=300, seconds=10.0
    )
    del tool.media[str(broken)]
    tool.rebuilds[str(broken)] = (300, 10.0)
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    clock = engine_tests.FakeClock()
    monkeypatch.setattr(
        bounded_capture, "_start_process",
        fake_spawn_for(tool, watched=False),
    )
    monkeypatch.setattr(
        tool_watchdog, "_start_process",
        fake_spawn_for(tool, watched=True),
    )
    outcomes = spy_bounded_outcomes(monkeypatch)

    engine = cleanup_engine.DayCleanup(
        str(day_folder),
        tool_path="ffmpeg",
        shape_reader=tool.shape,
        capability_probe=lambda: engine_tests.Settings(),
        index_check=engine_tests.ready_index_check,
        recycle=engine_tests._bin_writer(bin_folder),
        recycle_probe=lambda: None,
        free_space_bytes=lambda folder: 10 ** 13,
        clock=clock.monotonic,
        sleep=clock.sleep,
        growth_check_seconds=0.0,
    )
    result = engine.run()

    assert result.exit_code == cleanup_engine.EXIT_COMPLETE, result.reason
    day_files = [
        path.name
        for path in day_folder.iterdir()
        if path.suffix == ".mp4" and path.name.startswith("Alif_")
    ]
    assert len(day_files) == 1, day_files
    assert not broken.exists()
    assert not reference.exists()
    rebuilds = [command for command in tool.commands if "-dst" in command]
    assert len(rebuilds) == 1
    assert rebuilds[0][-2] == str(reference)
    assert tool.rebuild_outputs
    assert not os.path.exists(tool.rebuild_outputs[0])
    # The rebuild ran through the ordinary bounded route, and every ordinary
    # command around it also returned a complete bounded outcome.
    assert outcomes
    assert all(outcome.feed_complete for outcome in outcomes)
    for outcome in outcomes:
        assert_bounded(outcome)


def test_cut_and_rebuild_are_status_only_reducers():
    cut = clip_normalizer.build_piece_cut_command(
        "ffmpeg", "in.mp4", "piece-%03d.mp4"
    )
    cut_facts = cleanup_engine.reducer_for_command(cut).facts()
    assert isinstance(cut_facts, cleanup_engine.FailureEvidence)

    probe = clip_normalizer.build_encoder_probe_command(
        "ffmpeg", clip_normalizer.ENCODER_LADDER[0]
    )
    probe_reducer = cleanup_engine.reducer_for_command(probe)
    assert isinstance(probe_reducer, cleanup_engine.StatusOnlyReducer)
    assert probe_reducer.facts() is None

    rebuild = index_rebuild.build_rebuild_command(
        "untrunc.exe", "ref.mp4", "broken.mp4", "out.mp4"
    )
    rebuild_reducer = cleanup_engine.reducer_for_command(rebuild)
    assert isinstance(rebuild_reducer, cleanup_engine.StatusOnlyReducer)
    assert rebuild_reducer.facts() is None

    tolerant = cleanup_engine.build_tolerant_read_command("ffmpeg", "in.mp4")
    assert isinstance(
        cleanup_engine.reducer_for_command(tolerant).facts(),
        cleanup_engine.DecodeEvidence,
    )


@pytest.mark.parametrize("kind", ["healthy", "damaged", "soundless", "empty"])
def test_default_engine_never_uses_full_text_capture(tmp_path, monkeypatch, kind):
    import test_bounded_cleanup as bounded_tests
    import test_cleanup_engine as engine_tests
    import test_healing_ladder as healing

    forbid_full_capture(monkeypatch)
    root = tmp_path / "run"
    root.mkdir()
    day_folder, tool = bounded_tests.prepare_day(
        root, kind, engine_tests, healing
    )
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    monkeypatch.setattr(
        bounded_capture, "_start_process",
        bounded_tests.fake_spawn_for(tool, watched=False),
    )
    monkeypatch.setattr(
        tool_watchdog, "_start_process",
        bounded_tests.fake_spawn_for(tool, watched=True),
    )
    engine = bounded_tests.bounded_engine(
        day_folder, tool, bin_folder, engine_tests.FakeClock(), engine_tests
    )

    result = engine.run()

    assert result.exit_code == cleanup_engine.EXIT_COMPLETE, result.reason


def test_default_engine_single_clip_reencode_never_uses_full_text_capture(
    tmp_path, monkeypatch
):
    import test_bounded_cleanup as bounded_tests
    import test_cleanup_engine as engine_tests

    forbid_full_capture(monkeypatch)
    day_folder = tmp_path / engine_tests.DAY_FOLDER_NAME
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    tool = engine_tests.FakeRecordingTool()
    source = engine_tests.write_clip(
        person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
    )
    tool.shapes[str(source)] = clip_normalizer.PictureShape(960, 1280)
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    monkeypatch.setattr(
        bounded_capture, "_start_process",
        bounded_tests.fake_spawn_for(tool, watched=False),
    )
    monkeypatch.setattr(
        tool_watchdog, "_start_process",
        bounded_tests.fake_spawn_for(tool, watched=True),
    )
    engine = bounded_tests.bounded_engine(
        day_folder, tool, bin_folder, engine_tests.FakeClock(), engine_tests
    )

    result = engine.run()

    assert result.exit_code == cleanup_engine.EXIT_COMPLETE, result.reason
    assert any("-filter_complex" in command for command in tool.commands)


def test_watched_silence_exception_output_is_bounded_and_marked():
    class NoisySilentStream:
        def __init__(self):
            self.first = True
            self.closed = False

        def read1(self, size=-1):
            if self.closed:
                return b""
            if self.first:
                self.first = False
                return (
                    b"out_time_us=1000000\n"
                    b"frame=1\n"
                    b"n" * 100_000
                    + b"\n"
                )
            return b"still no new time\n"

        def close(self):
            self.closed = True

    class Process:
        def __init__(self, stream):
            self.stdout = stream
            self.terminated = False
            self.waited = False

        def wait(self, timeout=None):
            self.waited = True
            return 0

        def terminate(self):
            self.terminated = True

        def kill(self):
            pass

    stream = NoisySilentStream()
    process = Process(stream)
    clock = {"now": 0.0}

    def tick():
        clock["now"] += 30.0

    with pytest.raises(tool_watchdog.ToolWentSilent) as stopped:
        tool_watchdog.run_watched_command(
            ["ffmpeg", "-i", "in.mp4", "out.mp4"],
            spawn=lambda command: process,
            clock=lambda: clock["now"],
            poll_seconds=0.002,
            tick=tick,
            window_seconds=120.0,
            reducer=cleanup_engine.FailureFactsReducer(),
        )

    assert len(stopped.value.output) <= bounded_capture.MAX_DIAGNOSTIC_TEXT_CHARS
    assert bounded_capture.TRUNCATION_MARKER in stopped.value.output
    assert process.terminated is True
    assert stream.closed is True


def test_production_defaults_never_invoke_full_text_capture_on_error_paths(
    tmp_path, monkeypatch
):
    forbid_full_capture(monkeypatch)

    # Missing tool on both preflight routes: the default drains bounded and
    # reports the start failure without touching the legacy runner.
    def gone(command):
        raise OSError("tool vanished")

    monkeypatch.setattr(bounded_capture, "_start_process", gone)
    capability = clip_normalizer.probe_recording_tool(
        "ffmpeg", str(tmp_path / "work")
    )
    assert capability.ready is False
    assert "tool vanished" in capability.reason
    assert (
        clip_normalizer.probe_encoder("ffmpeg", clip_normalizer.ENCODER_LADDER[0])
        is False
    )
    reference = tmp_path / "ref.mp4"
    broken = tmp_path / "broken.mp4"
    reference.write_bytes(b"ref")
    broken.write_bytes(b"broken")
    assert index_rebuild.rebuild(
        str(reference), str(broken), str(tmp_path / "out.mp4")
    ).started is False
    missing_program = str(tmp_path / "missing-untrunc.exe")
    missing_check = index_rebuild.check_test_pair(
        missing_program, video_tool="ffmpeg"
    )
    assert missing_check.found is False
    assert missing_check.ready is False

    # Incomplete reader failure on a measurement goes through bounded capture
    # and refuses as unavailable, never through full text.
    def broken_reader(command):
        return FakeProcess(
            [b"frame=300\nout_time_us=10000000\n"],
            return_code=0,
            error=OSError("measurement pipe broke"),
        )

    monkeypatch.setattr(bounded_capture, "_start_process", broken_reader)
    with pytest.raises(cleanup_engine.EvidenceUnavailable):
        cleanup_checks.measure_file("ffmpeg", "a.mp4")

    # A forced noisy failure in a real default engine run still only drains
    # bounded evidence; the full-text seam stays untouched.
    import test_cleanup_engine as test_engine

    day_folder = tmp_path / "Clips-20260105"
    day_folder.mkdir()
    person = day_folder / "Alif"
    person.mkdir()
    tool = test_engine.FakeRecordingTool()
    test_engine.write_clip(
        person, "Alif_260105_231500.mp4", tool, frames=300, seconds=10.0
    )
    noisy_text = "fatal: " + "q" * 200_000

    def noisy_write_failure(command):
        is_write = "-show_entries" in command or (
            "-progress" not in command
            and bool(command)
            and command[-1] != "-"
            and "-i" in command
        )
        if is_write:
            return test_seam.LegacyCommandOutcome(1, noisy_text)
        return tool(command)

    from test_bounded_cleanup import fake_spawn_for

    monkeypatch.setattr(
        bounded_capture,
        "_start_process",
        fake_spawn_for(noisy_write_failure, watched=False),
    )
    monkeypatch.setattr(
        tool_watchdog,
        "_start_process",
        fake_spawn_for(noisy_write_failure, watched=True),
    )
    outcomes = spy_bounded_outcomes(monkeypatch)
    engine = cleanup_engine.DayCleanup(
        str(day_folder),
        tool_path="ffmpeg",
        capability_probe=lambda: type(
            "Ready",
            (),
            {"ready": True, "reason": "ready", "identity": "ffmpeg", "encoder": None},
        )(),
        index_check=lambda: index_rebuild.ToolCheck(
            ready=True,
            found=True,
            path=index_rebuild.default_tool_path(),
            sentence=index_rebuild.READY_SENTENCE,
        ),
        recycle=lambda path: None,
        recycle_probe=lambda: None,
        free_space_bytes=lambda folder: 10 ** 13,
        clock=lambda: 0.0,
        sleep=lambda seconds: None,
        growth_check_seconds=0.0,
        shape_reader=tool.shape,
    )
    result = engine.run()
    assert result.exit_code == cleanup_engine.EXIT_STOPPED
    assert outcomes
    assert all(
        outcome.stats.peak_retained_bytes <= bounded_capture.MAX_PEAK_RETAINED_BYTES
        for outcome in outcomes
    )
    assert any(outcome.diagnostic_truncated for outcome in outcomes)


def test_plain_output_object_cannot_select_legacy_full_text():
    import types

    plain = types.SimpleNamespace(
        return_code=0,
        output="frame=300\nout_time_us=10000000\nprogress=end\n",
    )
    with pytest.raises(TypeError):
        cleanup_engine.decoded_facts_from_outcome(plain)
    with pytest.raises(TypeError):
        cleanup_engine.outcome_diagnostic(plain)
    with pytest.raises(TypeError):
        clip_normalizer.probe_encoder(
            "ffmpeg",
            clip_normalizer.ENCODER_LADDER[0],
            runner=lambda command: plain,
        )
    assert not hasattr(clip_normalizer, "run_command")
    assert not hasattr(clip_normalizer, "CommandOutcome")
