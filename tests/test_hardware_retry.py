"""Ticket 18-07: retry a failed hardware group on another proved target.

The recording tool is always the deterministic fake.  Failures are injected
by wrapping the fake's runner, so every retry decision, command and scratch
file is observed through the public hardware-only engine entry.
"""

import logging
import os
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

import daily_cleanup
from core import clip_normalizer, hardware_encoding as hw, hardware_parallel, hardware_run
from core.cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    TEMP_PREFIX,
    DayCleanup,
)
from core.cleanup_gate import ProcessingGate, GATE_COUNT
from core.test_seam import LegacyCommandOutcome
from test_cleanup_engine import FakeBin, FakeClock, FakeRecordingTool, note_lines, write_clip
from test_hardware_encoding import (
    EncodeSpec,
    FakeTool,
    amd_inventory,
    intel_inventory,
    make_probe,
    nvidia_inventory,
)
from test_single_device_run import (
    DAY_FILE_NAME,
    DAY_FOLDER_NAME,
    make_target,
    ready_index_check,
    readiness_for,
)


def wait_for(predicate, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def is_hw_encode(command):
    if "-c:v" not in command:
        return False
    encoder = command[command.index("-c:v") + 1]
    if encoder == "copy":
        return False
    if command[-1] == "-":
        return False
    return any(str(encoder).endswith(suffix) for suffix in ("_nvenc", "_amf", "_qsv"))


def encoder_of(command):
    return command[command.index("-c:v") + 1]


def adapter_of_encoder(name):
    if name.endswith("_nvenc"):
        return "NVIDIA"
    if name.endswith("_amf"):
        return "AMD"
    if name.endswith("_qsv"):
        return "Intel"
    return name


def nv_h265():
    return make_target(
        "hevc_nvenc",
        inventory=nvidia_inventory(description="NVIDIA GeForce RTX 3050 Laptop GPU"),
    )


def nv_h264():
    return make_target(
        "h264_nvenc",
        inventory=nvidia_inventory(description="NVIDIA GeForce RTX 3050 Laptop GPU"),
    )


def amd_h265():
    return make_target("hevc_amf", inventory=amd_inventory())


def amd_h264():
    return make_target("h264_amf", inventory=amd_inventory())


def intel_h265():
    return make_target("hevc_qsv", inventory=intel_inventory())


@pytest.fixture(autouse=True)
def quiet_logging(tmp_path, monkeypatch):
    log_path = tmp_path / "logs" / "cleanup.log"
    monkeypatch.setattr(daily_cleanup, "log_file_path", lambda: str(log_path))
    monkeypatch.setenv("CLEANUP_GATE", "off")
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    root.handlers = []
    yield
    for handler in list(root.handlers):
        handler.close()
    root.handlers = saved_handlers
    root.setLevel(saved_level)


def make_day(tmp_path, people=("Alice",)):
    folder = tmp_path / DAY_FOLDER_NAME
    folder.mkdir()
    made = {}
    for person in people:
        pdir = folder / person
        pdir.mkdir()
        made[person] = pdir
    return folder, made


def add_reencode_clip(person_dir, person, tool, *, content=b"clip bytes"):
    source = write_clip(
        person_dir,
        f"{person}_260105_231500.mp4",
        tool,
        frames=300,
        seconds=10.0,
        content=content,
    )
    tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 480)
    return source


class FailingTool:
    """Wrap the fake tool and fail selected hardware encodes by encoder name."""

    def __init__(self, tool, failures):
        self.tool = tool
        self.failures = dict(failures)
        self.lock = threading.Lock()
        self.failures_seen = []

    def __call__(self, command):
        if is_hw_encode(command):
            encoder = encoder_of(command)
            with self.lock:
                rule = self.failures.get(encoder)
            if rule is not None:
                if callable(rule):
                    text = rule(command)
                else:
                    text = rule
                if text is not None:
                    with self.lock:
                        self.failures_seen.append(encoder)
                    return LegacyCommandOutcome(1, text)
        return self.tool(command)


def make_engine(
    folder,
    tool,
    runner,
    targets,
    *,
    free_space=None,
    disk_warn_bytes=1000,
    disk_stop_bytes=100,
    supervisor=None,
    stop_requested=None,
    gate=None,
    hardware_pin=None,
    hardware_reprobe=None,
):
    readiness = readiness_for(*targets)
    from test_cleanup_engine import enroll_recording_root_for

    enroll_recording_root_for(folder)
    return DayCleanup(
        str(folder),
        tool_path="ffmpeg",
        runner=runner,
        shape_reader=tool.shape,
        index_check=ready_index_check,
        recycle=FakeBin(),
        recycle_probe=lambda: None,
        free_space_bytes=free_space or (lambda _f: 10 ** 13),
        disk_warn_bytes=disk_warn_bytes,
        disk_stop_bytes=disk_stop_bytes,
        clock=FakeClock().monotonic,
        sleep=lambda _s: None,
        growth_check_seconds=0.0,
        wait_poll_seconds=0.05,
        max_wait_seconds=1.0,
        hardware_only=True,
        hardware_check=lambda: readiness,
        hardware_pin=hardware_pin,
        hardware_reprobe=hardware_reprobe,
        process_supervisor=supervisor,
        stop_requested=stop_requested,
        gate=gate,
        mutation_guard=None,
    )


def test_adapter_loss_rebuilds_group_on_supported_alternative(tmp_path):
    tool = FakeRecordingTool()
    failing = FailingTool(tool, {"hevc_nvenc": "No NVENC capable devices found"})
    folder, dirs = make_day(tmp_path, ("Alice",))
    source = add_reencode_clip(dirs["Alice"], "Alice", tool)
    engine = make_engine(folder, tool, failing, [nv_h265(), amd_h265()])
    result = engine.run()
    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert (folder / "Alice_20260105_231500.mp4").is_file()
    assert source.is_file() is False
    encodes = [cmd for cmd in tool.commands if is_hw_encode(cmd)]
    encoders = [encoder_of(cmd) for cmd in encodes]
    assert "hevc_nvenc" in failing.failures_seen
    assert encoders and all(name == "hevc_amf" for name in encoders)
    # The replacement is the whole group: the original adapter never runs twice.
    assert all(
        "libx264" not in " ".join(cmd) and "libx265" not in " ".join(cmd)
        for cmd in tool.commands
    )
    assert not list(folder.rglob(TEMP_PREFIX + "*"))
    assert any(line.startswith("FIXED") for line in note_lines(folder))


def assert_no_cpu_video_encoder(tool):
    for command in tool.commands:
        joined = " ".join(str(part) for part in command)
        assert "libx264" not in joined and "libx265" not in joined, joined


def day_file(person="Alice"):
    return f"{person}_20260105_231500.mp4"


def test_codec_specific_failure_uses_same_adapter_other_codec(tmp_path):
    tool = FakeRecordingTool()
    failing = FailingTool(tool, {"hevc_nvenc": "unsupported profile"})
    folder, dirs = make_day(tmp_path, ("Alice",))
    add_reencode_clip(dirs["Alice"], "Alice", tool)
    engine = make_engine(folder, tool, failing, [nv_h265(), nv_h264()])
    result = engine.run()
    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert (folder / day_file()).is_file()
    assert failing.failures_seen == ["hevc_nvenc"]
    encoders = [encoder_of(c) for c in tool.commands if is_hw_encode(c)]
    assert encoders and set(encoders) == {"h264_nvenc"}
    assert_no_cpu_video_encoder(tool)
    # The replacement command still carries its own explicit binding.
    replacement = [c for c in tool.commands if is_hw_encode(c)][0]
    assert "-gpu" in replacement and replacement[replacement.index("-gpu") + 1] == "0"


def test_adapter_loss_never_uses_same_adapter_other_codec(tmp_path):
    tool = FakeRecordingTool()
    failing = FailingTool(tool, {"hevc_nvenc": "No NVENC capable devices found"})
    folder, dirs = make_day(tmp_path, ("Alice",))
    source = add_reencode_clip(dirs["Alice"], "Alice", tool)
    engine = make_engine(folder, tool, failing, [nv_h265(), nv_h264()])
    result = engine.run()
    assert result.exit_code == EXIT_STOPPED
    assert source.is_file() and source.read_bytes() == b"clip bytes"
    assert not (folder / day_file()).exists()
    assert [c for c in tool.commands if is_hw_encode(c)] == []
    notes = "\n".join(note_lines(folder))
    assert "no different hardware attempt ran" in notes
    assert "hevc_nvenc" in notes and "NVENC" in notes
    assert_no_cpu_video_encoder(tool)


def test_exact_pin_refuses_a_different_encoder_name_on_retry(tmp_path):
    tool = FakeRecordingTool()
    failing = FailingTool(tool, {"hevc_nvenc": "No NVENC capable devices found"})
    folder, dirs = make_day(tmp_path, ("Alice",))
    source = add_reencode_clip(dirs["Alice"], "Alice", tool)
    pin = "hevc_nvenc"
    engine = make_engine(
        folder,
        tool,
        failing,
        [nv_h265(), amd_h265()],
        hardware_pin=pin,
    )
    result = engine.run()
    assert result.exit_code == EXIT_STOPPED
    assert source.is_file()
    assert not (folder / day_file()).exists()
    assert [c for c in tool.commands if is_hw_encode(c)] == []
    assert failing.failures_seen == ["hevc_nvenc"]


def test_probe_busy_reprobe_is_shared_once_between_startup_and_runtime(tmp_path):
    inventory = nvidia_inventory()
    tool = FakeTool()
    busy = EncodeSpec(status=1, output="device busy")
    tool.script("hevc_nvenc", "-gpu 0", busy, EncodeSpec())
    tool.script("h264_nvenc", "-gpu 0", EncodeSpec())
    probe, clock = make_probe(inventory, tool, tmp_path=tmp_path)
    readiness = probe.check()
    assert readiness.ready is True
    assert [t.encoder.name for t in readiness.targets] == ["h264_nvenc"]
    assert clock.sleeps == []
    target = nv_h265()
    refreshed = probe.reprobe_busy(target)
    assert refreshed is not None
    assert clock.sleeps == [30.0]
    calls_after = len(tool.encode_calls)
    # The one allowance is spent for the invocation.
    assert probe.reprobe_busy(target) is None
    assert clock.sleeps == [30.0]
    assert len(tool.encode_calls) == calls_after


def test_probe_runtime_busy_reprobe_cannot_reuse_startup_allowance(tmp_path):
    inventory = nvidia_inventory()
    tool = FakeTool()
    busy = EncodeSpec(status=1, output="device busy")
    tool.script("hevc_nvenc", "-gpu 0", busy, busy, busy)
    probe, clock = make_probe(inventory, tool, tmp_path=tmp_path)
    readiness = probe.check(pin="hevc_nvenc")
    assert readiness.ready is False
    assert clock.sleeps == [30.0]
    calls_after = len(tool.encode_calls)
    assert probe.reprobe_busy(nv_h265()) is None
    assert clock.sleeps == [30.0]
    assert len(tool.encode_calls) == calls_after


class BlockingTool:
    """Block selected hardware encode commands until a test releases them."""

    def __init__(self, inner, matches):
        self.inner = inner
        self.matches = matches
        self.started = threading.Event()
        self.release = threading.Event()
        self.blocked_encoders = []

    def __call__(self, command):
        if is_hw_encode(command) and self.matches(command):
            self.blocked_encoders.append(encoder_of(command))
            self.started.set()
            self.release.wait(timeout=10.0)
        return self.inner(command)


def test_external_busy_spends_one_reprobe_and_never_returns_group_to_same_target(
    tmp_path,
):
    tool = FakeRecordingTool()
    seen = {"count": 0}
    lock = threading.Lock()

    def fail_first(command):
        with lock:
            seen["count"] += 1
            if seen["count"] == 1:
                return "device busy: session is busy"
        return None

    failing = FailingTool(tool, {"hevc_nvenc": fail_first})
    folder, dirs = make_day(tmp_path, ("Alice", "Bob"))
    for person in ("Alice", "Bob"):
        add_reencode_clip(dirs[person], person, tool)
    reprobed = []
    callback_targets = []

    def reprobe(target):
        callback_targets.append(target)
        reprobed.append(threading.current_thread().name)
        return target

    engine = make_engine(
        folder,
        tool,
        failing,
        [nv_h265()],
        hardware_reprobe=reprobe,
    )
    result = engine.run()
    # Alice's group never returns to the busy target; Bob may use it after
    # the single bounded re-probe.
    assert result.exit_code == EXIT_STOPPED
    assert (folder / day_file("Bob")).is_file()
    alice_source = dirs["Alice"] / "Alice_260105_231500.mp4"
    assert alice_source.is_file()
    assert not (folder / day_file("Alice")).exists()
    assert len(callback_targets) == 1
    assert len(reprobed) == 1
    assert failing.failures_seen == ["hevc_nvenc"]


def test_busy_reprobe_failure_quarantines_target_once(tmp_path):
    tool = FakeRecordingTool()
    failing = FailingTool(
        tool, {"hevc_nvenc": "device busy: session is busy", "hevc_amf": None}
    )
    folder, dirs = make_day(tmp_path, ("Alice", "Bob"))
    for person in ("Alice", "Bob"):
        add_reencode_clip(dirs[person], person, tool)
    calls = []

    def reprobe(target):
        calls.append(target)
        return None

    engine = make_engine(
        folder,
        tool,
        failing,
        [nv_h265(), amd_h265()],
        hardware_reprobe=reprobe,
    )
    result = engine.run()
    assert result.exit_code == EXIT_COMPLETE, result.reason
    # Alice failed nv busy and replaced on AMD; Bob used AMD because nv stayed
    # unavailable after its one failed busy re-probe.
    assert len(calls) == 1
    assert (folder / day_file("Alice")).is_file()
    assert (folder / day_file("Bob")).is_file()
    assert set(encoder_of(c) for c in tool.commands if is_hw_encode(c)) == {
        "hevc_amf"
    }


def test_occupied_alternative_is_awaited_without_busy_reprobe_or_deadlock(
    tmp_path,
):
    tool = FakeRecordingTool()
    failing = FailingTool(tool, {"hevc_nvenc": "No NVENC capable devices found"})
    bob_block = BlockingTool(
        tool, lambda command: "Bob" in " ".join(str(p) for p in command)
    )
    failing.tool = bob_block
    folder, dirs = make_day(tmp_path, ("Alice", "Bob"))
    for person in ("Alice", "Bob"):
        add_reencode_clip(dirs[person], person, tool)
    reprobe_calls = []
    engine = make_engine(
        folder,
        tool,
        failing,
        [nv_h265(), amd_h265()],
        hardware_reprobe=lambda target: reprobe_calls.append(target),
    )
    thread = threading.Thread(target=lambda: engine.run(), daemon=True)
    thread.start()
    try:
        assert bob_block.started.wait(timeout=8.0), "Bob did not occupy AMD"
        # Alice failed on NVENC and is waiting for occupied AMD.  Give the
        # coordinator a moment to settle into the wait.
        time.sleep(0.1)
        assert thread.is_alive()
        assert reprobe_calls == []
        bob_block.release.set()
        thread.join(timeout=10.0)
        assert not thread.is_alive()
        assert (folder / day_file("Alice")).is_file()
        assert (folder / day_file("Bob")).is_file()
        assert_no_cpu_video_encoder(tool)
        assert reprobe_calls == []
    finally:
        bob_block.release.set()
        thread.join(timeout=5.0)


class MutableDrive:
    def __init__(self, free):
        self.free = free
        self.lock = threading.Lock()

    def __call__(self, _folder):
        with self.lock:
            return self.free

    def set(self, value):
        with self.lock:
            self.free = value


class SharedClock:
    def __init__(self):
        self.now = 0.0
        self.lock = threading.Lock()

    def monotonic(self):
        with self.lock:
            return self.now

    def sleep(self, seconds):
        with self.lock:
            self.now += seconds

    def advance(self, seconds):
        with self.lock:
            self.now += seconds


class FakeSupervisor:
    def __init__(self, release=None):
        self.release = release
        self.shutdown_calls = 0

    def shutdown_and_confirm(self):
        self.shutdown_calls += 1
        if self.release is not None:
            self.release.set()
        return True, ""


def test_admitted_replacement_finishes_during_gate_hold(tmp_path):
    tool = FakeRecordingTool()
    release = threading.Event()
    blocking = BlockingTool(
        tool,
        lambda command: encoder_of(command) == "hevc_amf"
        and "Alice" in " ".join(str(p) for p in command),
    )
    blocking.release = release
    failing = FailingTool(
        blocking, {"hevc_nvenc": "No NVENC capable devices found"}
    )
    folder = tmp_path / DAY_FOLDER_NAME
    folder.mkdir()
    shared = folder / "Shared"
    shared.mkdir()
    for person in ("Alice", "Carol"):
        source = write_clip(
            shared, f"{person}_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 480)
    clock = SharedClock()
    state = {"count": 0}
    gate = ProcessingGate(
        mode=GATE_COUNT,
        threshold=2,
        settle_seconds=2,
        poll_seconds=1,
        count_reader=lambda: state["count"],
        clock=clock.monotonic,
        sleep=clock.sleep,
    )
    engine = make_engine(
        folder, tool, failing, [nv_h265(), amd_h265()], gate=gate
    )
    box = {}
    thread = threading.Thread(
        target=lambda: box.setdefault("result", engine.run()), daemon=True
    )
    thread.start()
    try:
        assert blocking.started.wait(timeout=8.0), "replacement did not start"
        state["count"] = 3
        clock.advance(1)
        assert wait_for(lambda: gate.state == "finishing then holding", 3.0)
        # Carol shares Alice's source folder and must stay blocked by claims.
        time.sleep(0.1)
        carol_started = any(
            is_hw_encode(c) and "Carol" in " ".join(str(p) for p in c)
            for c in tool.commands
        )
        assert not carol_started
        release.set()
        assert wait_for(
            lambda: (folder / day_file("Alice")).is_file() and gate.state == "held",
            5.0,
        )
        assert not any(
            is_hw_encode(c) and "Carol" in " ".join(str(p) for p in c)
            for c in tool.commands
        )
        # Fresh settling opens the gate for unrelated work again.
        state["count"] = 0
        clock.advance(1)
        assert wait_for(lambda: gate.state == "opened", 3.0)
        clock.advance(2)
        assert wait_for(
            lambda: any(
                is_hw_encode(c) and "Carol" in " ".join(str(p) for p in c)
                for c in tool.commands
            ),
            5.0,
        )
        thread.join(timeout=10.0)
        assert not thread.is_alive()
        assert box["result"].exit_code == EXIT_COMPLETE
        assert (folder / day_file("Carol")).is_file()
        assert_no_cpu_video_encoder(tool)
    finally:
        release.set()
        thread.join(timeout=5.0)


def test_reboot_during_replacement_prevents_publication_and_keeps_originals(
    tmp_path,
):
    tool = FakeRecordingTool()
    release = threading.Event()
    blocking = BlockingTool(
        tool, lambda command: encoder_of(command) == "hevc_amf"
    )
    blocking.release = release
    failing = FailingTool(
        blocking, {"hevc_nvenc": "No NVENC capable devices found"}
    )
    folder, dirs = make_day(tmp_path, ("Alice",))
    source = add_reencode_clip(dirs["Alice"], "Alice", tool)
    supervisor = FakeSupervisor(release)
    stopping = {"now": False}
    engine = make_engine(
        folder,
        tool,
        failing,
        [nv_h265(), amd_h265()],
        supervisor=supervisor,
        stop_requested=lambda: stopping["now"],
    )
    box = {}
    thread = threading.Thread(
        target=lambda: box.setdefault("result", engine.run()), daemon=True
    )
    thread.start()
    try:
        assert blocking.started.wait(timeout=8.0), "replacement did not start"
        stopping["now"] = True
        thread.join(timeout=8.0)
        assert not thread.is_alive()
        assert box["result"].exit_code == EXIT_STOPPED
        assert supervisor.shutdown_calls >= 1
        assert source.is_file() and source.read_bytes() == b"clip bytes"
        assert not (folder / day_file()).exists()
        assert blocking.blocked_encoders == ["hevc_amf"]
        notes = note_lines(folder)
        assert not any(
            line.startswith(("FIXED", "MERGED", "COMPLETE", "LOST", "EMPTY"))
            for line in notes
        )
    finally:
        release.set()
        thread.join(timeout=5.0)


def test_disk_stop_prohibits_replacement(tmp_path):
    tool = FakeRecordingTool()
    drive = MutableDrive(10 ** 9)

    def nv_fails(command):
        drive.set(500)
        return "No NVENC capable devices found"

    failing = FailingTool(tool, {"hevc_nvenc": nv_fails})
    folder, dirs = make_day(tmp_path, ("Alice",))
    source = add_reencode_clip(dirs["Alice"], "Alice", tool)
    engine = make_engine(
        folder,
        tool,
        failing,
        [nv_h265(), amd_h265()],
        free_space=drive,
    )
    result = engine.run()
    assert result.exit_code == EXIT_STOPPED
    assert source.is_file() and source.read_bytes() == b"clip bytes"
    assert not (folder / day_file()).exists()
    assert [c for c in tool.commands if is_hw_encode(c)] == []
    assert_no_cpu_video_encoder(tool)


class OneAtATimeGate:
    """Admit the first group, then stay closed until the test opens it."""

    def __init__(self):
        self.first = True
        self.opened = False
        self.person = ""

    def begin(self):
        return True

    def parallel_poll(self):
        pass

    def parallel_try_admit(self):
        if self.first:
            self.first = False
            return True
        return self.opened

    def parallel_started(self, person):
        self.person = person

    def parallel_ended(self, person):
        self.person = ""


def test_retry_keeps_reservation_and_defers_other_group(tmp_path):
    tool = FakeRecordingTool()
    release = threading.Event()
    blocking = BlockingTool(
        tool,
        lambda command: encoder_of(command) == "hevc_amf"
        and "Alice" in " ".join(str(p) for p in command),
    )
    blocking.release = release
    drive = MutableDrive(10 ** 9)

    def nv_fails(command):
        drive.set(5000)
        return "unsupported profile"

    failing = FailingTool(blocking, {"hevc_nvenc": nv_fails})
    folder, dirs = make_day(tmp_path, ("Alice", "Bob"))
    for person in ("Alice", "Bob"):
        add_reencode_clip(dirs[person], person, tool, content=b"x" * 2000)
    gate = OneAtATimeGate()
    engine = make_engine(
        folder,
        tool,
        failing,
        [nv_h265(), nv_h264(), amd_h265()],
        free_space=drive,
        gate=gate,
    )
    box = {}
    thread = threading.Thread(
        target=lambda: box.setdefault("result", engine.run()), daemon=True
    )
    thread.start()
    try:
        assert blocking.started.wait(timeout=8.0), "replacement did not start"
        # Alice admitted first; now let Bob try to admit while Alice's
        # replacement holds its active reservation at 5000 bytes free.
        gate.opened = True
        time.sleep(0.15)
        assert not any(
            is_hw_encode(c) and "Bob" in " ".join(str(p) for p in c)
            for c in tool.commands
        )
        release.set()
        thread.join(timeout=10.0)
        assert not thread.is_alive()
        assert box["result"].exit_code == EXIT_COMPLETE, box["result"].reason
        assert (folder / day_file("Alice")).is_file()
        assert (folder / day_file("Bob")).is_file()
        assert_no_cpu_video_encoder(tool)
    finally:
        release.set()
        thread.join(timeout=5.0)


def test_disk_reservation_accounts_for_retry_without_discounting_leftover_scratch(
    tmp_path,
):
    folder = tmp_path / "day"
    folder.mkdir()
    volume = hardware_parallel._volume_key(str(folder))
    reservation = hardware_parallel.DiskReservation(
        group_index=0,
        token="",
        note_dir=str(tmp_path / "no-note-dir"),
        base_peaks={volume: 4000},
        day_volume=volume,
    )
    leftover = folder / f"{TEMP_PREFIX}oldtoken-part.mp4"
    leftover.write_bytes(b"x" * 500)
    # During the retry wait the reservation still demands the full future peak;
    # leftover scratch is already reflected in measured free space.
    assert reservation.future_growth(volume, str(folder)) == 4000
    assert leftover.is_file()
    reservation.token = "newtoken"
    current = folder / f"{TEMP_PREFIX}newtoken-part.mp4"
    current.write_bytes(b"y" * 700)
    assert reservation.future_growth(volume, str(folder)) == 3300
    assert leftover.is_file()
    current.unlink()
    leftover.unlink()
    assert reservation.future_growth(volume, str(folder)) == 4000


def test_ambiguous_input_failure_is_not_retried_on_another_target(tmp_path):
    tool = FakeRecordingTool()
    failing = FailingTool(tool, {"hevc_nvenc": "invalid data found when reading"})
    folder, dirs = make_day(tmp_path, ("Alice",))
    source = add_reencode_clip(dirs["Alice"], "Alice", tool)
    engine = make_engine(folder, tool, failing, [nv_h265(), amd_h265()])
    result = engine.run()
    assert result.exit_code == EXIT_STOPPED
    assert source.is_file()
    assert not (folder / day_file()).exists()
    assert [c for c in tool.commands if is_hw_encode(c)] == []
    assert failing.failures_seen == ["hevc_nvenc"]
    assert_no_cpu_video_encoder(tool)


def test_proof_join_rejection_is_not_retried_on_another_target(tmp_path):
    tool = FakeRecordingTool()
    failing = FailingTool(tool, {})
    folder, person = make_day(tmp_path, ("Alice",))
    first = write_clip(
        person["Alice"], "Alice_260105_230000.mp4", tool, frames=300, seconds=10.0
    )
    second = write_clip(
        person["Alice"], "Alice_260105_233000.mp4", tool, frames=300, seconds=10.0
    )
    for path in (first, second):
        tool.shapes[str(path)] = clip_normalizer.PictureShape(640, 480)

    def runner(command):
        outcome = failing(command)
        if (
            outcome.return_code == 0
            and "-f" in command
            and command[command.index("-f") + 1] == "concat"
            and "group-" not in os.path.basename(command[-1])
        ):
            output = command[-1]
            tool.media[output] = (600, 20.0 + 8 / 30)
            tool.converted[output] = 600
            tool.sound_ends[output] = 20.0 + 8 / 30 + 0.010
        return outcome

    engine = make_engine(folder, tool, runner, [nv_h265(), amd_h265()])
    result = engine.run()
    assert result.exit_code == EXIT_STOPPED
    assert first.is_file() and second.is_file()
    assert not (folder / "Alice_20260105_230000.mp4").exists()
    encodes = [c for c in tool.commands if is_hw_encode(c)]
    assert encodes and all(encoder_of(c) == "hevc_nvenc" for c in encodes)
    assert_no_cpu_video_encoder(tool)


def test_disk_failure_is_not_retried_on_another_target(tmp_path):
    tool = FakeRecordingTool()
    failing = FailingTool(tool, {"hevc_nvenc": "No space left on device"})
    folder, dirs = make_day(tmp_path, ("Alice",))
    source = add_reencode_clip(dirs["Alice"], "Alice", tool)
    engine = make_engine(folder, tool, failing, [nv_h265(), amd_h265()])
    result = engine.run()
    assert result.exit_code == EXIT_STOPPED
    assert source.is_file()
    assert not (folder / day_file()).exists()
    assert [c for c in tool.commands if is_hw_encode(c)] == []
    assert_no_cpu_video_encoder(tool)


def test_publication_failure_is_not_retried_on_another_target(tmp_path, monkeypatch):
    tool = FakeRecordingTool()
    failing = FailingTool(tool, {})
    folder, dirs = make_day(tmp_path, ("Alice",))
    source = add_reencode_clip(dirs["Alice"], "Alice", tool)
    real_run = hardware_run.run_group_attempt

    def run_then_change(attempt):
        outcome = real_run(attempt)
        Path(attempt.clip_paths[0]).write_bytes(b"changed after staging")
        return outcome

    monkeypatch.setattr(hardware_run, "run_group_attempt", run_then_change)
    engine = make_engine(folder, tool, failing, [nv_h265(), amd_h265()])
    result = engine.run()
    assert result.exit_code == EXIT_STOPPED
    assert source.is_file() and source.read_bytes() == b"changed after staging"
    assert not (folder / day_file()).exists()
    encodes = [c for c in tool.commands if is_hw_encode(c)]
    assert encodes and all(encoder_of(c) == "hevc_nvenc" for c in encodes)
    assert_no_cpu_video_encoder(tool)


def test_exhausted_group_exits_1_with_originals_intact_and_earlier_group_stands(
    tmp_path,
):
    tool = FakeRecordingTool()

    def fail_bob(command):
        if "Bob" in " ".join(str(p) for p in command):
            return "No NVENC capable devices found"
        return None

    failing = FailingTool(tool, {"hevc_nvenc": fail_bob})
    folder, dirs = make_day(tmp_path, ("Alice", "Bob"))
    alice_source = add_reencode_clip(dirs["Alice"], "Alice", tool)
    bob_source = add_reencode_clip(dirs["Bob"], "Bob", tool)
    engine = make_engine(folder, tool, failing, [nv_h265()])
    result = engine.run()
    assert result.exit_code == EXIT_STOPPED
    # Alice's completed group stands.
    assert (folder / day_file("Alice")).is_file()
    assert not alice_source.exists()
    # Bob's group is unfinished with its Original intact and no false verdict.
    assert bob_source.is_file() and bob_source.read_bytes() == b"clip bytes"
    assert not (folder / day_file("Bob")).exists()
    notes = note_lines(folder)
    assert any(line.startswith("FIXED") and "Alice" in line for line in notes)
    assert not any(
        line.startswith(("FIXED", "MERGED", "RECYCLED", "LOST", "EMPTY"))
        and "Bob" in line
        for line in notes
    )
    assert_no_cpu_video_encoder(tool)


def test_at_most_two_group_attempts_when_replacement_also_fails(tmp_path, caplog):
    tool = FakeRecordingTool()
    failing = FailingTool(
        tool,
        {
            "hevc_nvenc": "No NVENC capable devices found",
            "hevc_amf": "AMF initialisation failed",
        },
    )
    folder, dirs = make_day(tmp_path, ("Alice",))
    source = add_reencode_clip(dirs["Alice"], "Alice", tool)
    caplog.set_level(logging.INFO, logger="core.hardware_parallel")
    engine = make_engine(folder, tool, failing, [nv_h265(), amd_h265()])
    result = engine.run()
    assert result.exit_code == EXIT_STOPPED
    assert source.is_file()
    assert not (folder / day_file()).exists()
    assert failing.failures_seen == ["hevc_nvenc", "hevc_amf"]
    assert "replacement hardware attempt 2 starts" in caplog.text
    assert "attempt 3" not in caplog.text
    notes = "\n".join(note_lines(folder))
    assert "2 hardware attempt(s)" in notes
    assert_no_cpu_video_encoder(tool)


def test_cpu_target_can_never_enter_replacement_commands(tmp_path):
    tool = FakeRecordingTool()
    failing = FailingTool(tool, {"hevc_nvenc": "No NVENC capable devices found"})
    folder, dirs = make_day(tmp_path, ("Alice",))
    source = add_reencode_clip(dirs["Alice"], "Alice", tool)
    nv = nv_h265()
    cpu_encoder = clip_normalizer.encoder_by_name("libx264")
    cpu_target = hw.HardwareTarget(
        adapter=nv.adapter,
        encoder=cpu_encoder,
        backend="CPU",
        binding=nv.binding,
        recipe=hw.recipe_for(cpu_encoder),
        tool_path="ffmpeg",
    )
    engine = make_engine(folder, tool, failing, [nv, cpu_target])
    result = engine.run()
    assert result.exit_code == EXIT_STOPPED
    assert source.is_file()
    assert not (folder / day_file()).exists()
    assert [c for c in tool.commands if is_hw_encode(c)] == []
    assert_no_cpu_video_encoder(tool)


def test_unrelated_group_finishes_after_an_exhausted_group(tmp_path):
    tool = FakeRecordingTool()
    failing = FailingTool(
        tool,
        {
            "hevc_nvenc": "No NVENC capable devices found",
            "hevc_amf": "AMF initialisation failed",
        },
    )
    folder = tmp_path / DAY_FOLDER_NAME
    folder.mkdir()
    shared = folder / "Shared"
    shared.mkdir()
    alice_source = add_reencode_clip(shared, "Alice", tool)
    add_reencode_clip(shared, "Bob", tool)
    engine = make_engine(
        folder, tool, failing, [nv_h265(), amd_h265(), intel_h265()]
    )
    result = engine.run()
    assert result.exit_code == EXIT_STOPPED
    assert alice_source.is_file()
    assert not (folder / day_file("Alice")).exists()
    # Bob shares the source folder, so he waits until Alice exhausts her two
    # allowed attempts on NVIDIA and AMD, then uses the untouched third target.
    assert (folder / day_file("Bob")).is_file()
    encoders = [encoder_of(c) for c in tool.commands if is_hw_encode(c)]
    assert "hevc_qsv" in encoders
    assert_no_cpu_video_encoder(tool)
