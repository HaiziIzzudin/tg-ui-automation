"""Ticket 18-06: multi-GPU coordinator for --hardware-only Daily Cleanup."""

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
from core import clip_normalizer, hardware_encoding as hw, hardware_run, promotion_record
from core.cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    TEMP_PREFIX,
    DayCleanup,
    DayResult,
)
from core.cleanup_gate import ProcessingGate, GATE_COUNT
from core.test_seam import LegacyCommandOutcome
from test_cleanup_engine import (
    FakeBin,
    FakeClock,
    FakeRecordingTool,
    note_lines,
    write_clip,
)
from test_hardware_encoding import (
    amd_inventory,
    combined_inventory,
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
    return any(
        str(encoder).endswith(suffix)
        for suffix in ("_nvenc", "_amf", "_qsv")
    )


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


class ScheduledTool:
    """Wrap the fake tool, recording real concurrent encode intervals."""

    def __init__(self, tool, *, expected_overlap=0, slow=None, block=None):
        self.tool = tool
        self.tool_lock = threading.Lock()
        self.lock = threading.Lock()
        self.intervals = []
        self.active_by_adapter = {}
        self.max_concurrent = 0
        self.expected_overlap = expected_overlap
        self.slow = dict(slow or {})
        self.block = block or {}
        self.both_started = threading.Event()
        self.encode_started = set()
        self.encode_count = 0
        self.after_encode = {}

    def __call__(self, command):
        if is_hw_encode(command):
            encoder = encoder_of(command)
            adapter = adapter_of_encoder(encoder)
            joined = " ".join(str(part) for part in command)
            person = self._person_of(command)
            with self.lock:
                self.encode_count += 1
                self.encode_started.add(person)
                self.active_by_adapter[adapter] = self.active_by_adapter.get(adapter, 0) + 1
                total_active = sum(self.active_by_adapter.values())
                self.max_concurrent = max(self.max_concurrent, total_active)
                if total_active >= 2:
                    self.both_started.set()
                start = time.monotonic()
                marker = "start"
            if self.expected_overlap >= 2:
                self.both_started.wait(timeout=5.0)
            gate = self.block.get(person)
            if gate is not None:
                gate.wait(timeout=10.0)
            delay = self.slow.get(person, 0.01)
            if delay:
                time.sleep(delay)
            with self.tool_lock:
                outcome = self.tool(command)
            with self.lock:
                end = time.monotonic()
                self.intervals.append((start, end, adapter, person, encoder))
                self.active_by_adapter[adapter] -= 1
            hook = self.after_encode.get(person)
            if hook is not None:
                hook()
            return outcome
        with self.tool_lock:
            return self.tool(command)

    @staticmethod
    def _person_of(command):
        joined = " ".join(str(part) for part in command)
        for name in ("Alice", "Bob", "Carol"):
            if name in joined:
                return name
        return "?"


def nv_h265(description=None):
    return make_target(
        "hevc_nvenc",
        inventory=nvidia_inventory(description=description or "NVIDIA GeForce RTX 3050 Laptop GPU"),
    )


def nv_h264(description=None):
    return make_target(
        "h264_nvenc",
        inventory=nvidia_inventory(description=description or "NVIDIA GeForce RTX 3050 Laptop GPU"),
    )


def amd_h265():
    return make_target("hevc_amf", inventory=amd_inventory())


def amd_h264():
    return make_target("h264_amf", inventory=amd_inventory())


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


class FakeSupervisor:
    def __init__(self, release=None):
        self.release = release
        self.shutdown_calls = 0

    def shutdown_and_confirm(self):
        self.shutdown_calls += 1
        if self.release is not None:
            self.release.set()
        return True, ""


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
        process_supervisor=supervisor,
        stop_requested=stop_requested,
        gate=gate,
        mutation_guard=None,
    )


def run_in_thread(engine):
    box = {}

    def target():
        box["result"] = engine.run()

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, box


def fixed_order(folder):
    return [
        line for line in note_lines(folder) if line.startswith(("FIXED", "MERGED"))
    ]


# ---------------------------------------------------------------------------
# Scheduler: devices, codecs, claims, ordered publication
# ---------------------------------------------------------------------------


def test_two_distinct_devices_overlap_and_report_in_group_order(tmp_path):
    tool = FakeRecordingTool()
    wrapper = ScheduledTool(
        tool,
        expected_overlap=2,
        slow={"Alice": 0.18, "Bob": 0.01},
    )
    folder, dirs = make_day(tmp_path, ("Alice", "Bob"))
    for person in ("Alice", "Bob"):
        add_reencode_clip(dirs[person], person, tool)
    engine = make_engine(
        folder, tool, wrapper, [nv_h265(), amd_h265()]
    )
    result = engine.run()
    assert result.exit_code == EXIT_COMPLETE
    assert (folder / "Alice_20260105_231500.mp4").is_file()
    assert (folder / "Bob_20260105_231500.mp4").is_file()
    # Real overlapping encode intervals on two different adapters.
    assert len(wrapper.intervals) >= 2
    adapters = {item[2] for item in wrapper.intervals}
    assert adapters == {"NVIDIA", "AMD"}
    overlap = any(
        first[0] < second[1] and second[0] < first[1]
        and first[2] != second[2]
        for first in wrapper.intervals
        for second in wrapper.intervals
    )
    assert overlap
    # Bob finished first, but the note reports Alice then Bob.
    order = fixed_order(folder)
    assert "Alice" in order[0] and "Bob" in order[1]
    # Each person's encodes all named one encoder, never mixed.
    for person in ("Alice", "Bob"):
        encoders = {
            encoder_of(cmd)
            for cmd in tool.commands
            if is_hw_encode(cmd) and person in " ".join(str(p) for p in cmd)
        }
        assert len(encoders) == 1, encoders


def test_one_group_never_splits_across_two_devices(tmp_path):
    tool = FakeRecordingTool()
    wrapper = ScheduledTool(tool)
    folder, dirs = make_day(tmp_path, ("Alice",))
    add_reencode_clip(dirs["Alice"], "Alice", tool)
    engine = make_engine(folder, tool, wrapper, [nv_h265(), amd_h265()])
    result = engine.run()
    assert result.exit_code == EXIT_COMPLETE
    encoders = {encoder_of(cmd) for cmd in tool.commands if is_hw_encode(cmd)}
    assert len(encoders) == 1
    assert len({item[2] for item in wrapper.intervals}) == 1


def test_single_adapter_with_two_codecs_allows_one_in_flight_group(tmp_path):
    tool = FakeRecordingTool()
    wrapper = ScheduledTool(tool, slow={"Alice": 0.12, "Bob": 0.02})
    folder, dirs = make_day(tmp_path, ("Alice", "Bob"))
    for person in ("Alice", "Bob"):
        add_reencode_clip(dirs[person], person, tool)
    engine = make_engine(
        folder, tool, wrapper, [nv_h265(), nv_h264()]
    )
    result = engine.run()
    assert result.exit_code == EXIT_COMPLETE
    assert (folder / "Alice_20260105_231500.mp4").is_file()
    assert (folder / "Bob_20260105_231500.mp4").is_file()
    assert wrapper.max_concurrent == 1


def test_idle_h264_device_runs_while_another_groups_h265_is_occupied(tmp_path):
    tool = FakeRecordingTool()
    wrapper = ScheduledTool(tool, expected_overlap=2, slow={"Alice": 0.15, "Bob": 0.05})
    folder, dirs = make_day(tmp_path, ("Alice", "Bob"))
    for person in ("Alice", "Bob"):
        add_reencode_clip(dirs[person], person, tool)
    # Adapter A (NVIDIA) has H.265 and H.264 proved; adapter B (AMD) only H.264.
    engine = make_engine(
        folder, tool, wrapper, [nv_h265(), nv_h264(), amd_h264()]
    )
    result = engine.run()
    assert result.exit_code == EXIT_COMPLETE
    assert wrapper.max_concurrent >= 2
    by_person = {}
    for _start, _end, adapter, person, encoder in wrapper.intervals:
        by_person.setdefault(person, set()).add((adapter, encoder))
    assert ("NVIDIA", "hevc_nvenc") in by_person["Alice"]
    assert ("AMD", "h264_amf") in by_person["Bob"]
    assert (folder / "Alice_20260105_231500.mp4").is_file()
    assert (folder / "Bob_20260105_231500.mp4").is_file()


def test_groups_sharing_a_source_folder_do_not_overlap(tmp_path):
    tool = FakeRecordingTool()
    wrapper = ScheduledTool(tool, slow={"Alice": 0.12, "Bob": 0.02})
    folder = tmp_path / DAY_FOLDER_NAME
    folder.mkdir()
    shared = folder / "Shared"
    shared.mkdir()
    for person in ("Alice", "Bob"):
        source = write_clip(
            shared, f"{person}_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 480)
    engine = make_engine(
        folder, tool, wrapper, [nv_h265(), amd_h265()]
    )
    result = engine.run()
    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert wrapper.max_concurrent == 1
    assert (folder / "Alice_20260105_231500.mp4").is_file()
    assert (folder / "Bob_20260105_231500.mp4").is_file()


def test_destination_slot_alias_conflict_publishes_nothing(tmp_path):
    tool = FakeRecordingTool()
    wrapper = ScheduledTool(tool)
    folder = tmp_path / DAY_FOLDER_NAME
    folder.mkdir()
    for folder_name, person in (("AliceFolder", "Alice"), ("AliceOther", "alice")):
        pdir = folder / folder_name
        pdir.mkdir()
        source = write_clip(
            pdir, f"{person}_260105_231500.mp4", tool, frames=300, seconds=10.0
        )
        tool.shapes[str(source)] = clip_normalizer.PictureShape(640, 480)
    engine = make_engine(folder, tool, wrapper, [nv_h265(), amd_h265()])
    result = engine.run()
    assert result.exit_code == EXIT_STOPPED
    assert wrapper.intervals == []
    assert not list(folder.glob("*_20260105_*.mp4"))
    notes = note_lines(folder)
    assert any(line.startswith("SKIPPED") for line in notes)


def test_simultaneous_ready_results_publish_one_at_a_time_in_order(tmp_path, monkeypatch):
    tool = FakeRecordingTool()
    wrapper = ScheduledTool(tool, expected_overlap=2, slow={"Alice": 0.01, "Bob": 0.01})
    folder, dirs = make_day(tmp_path, ("Alice", "Bob"))
    for person in ("Alice", "Bob"):
        add_reencode_clip(dirs[person], person, tool)
    active = {"now": 0, "max": 0}
    order = []
    original = promotion_record.PromotionPublisher.publish

    def serialized(self, **kwargs):
        active["now"] += 1
        active["max"] = max(active["max"], active["now"])
        order.append(kwargs["person"])
        time.sleep(0.05)
        try:
            return original(self, **kwargs)
        finally:
            active["now"] -= 1

    monkeypatch.setattr(promotion_record.PromotionPublisher, "publish", serialized)
    engine = make_engine(folder, tool, wrapper, [nv_h265(), amd_h265()])
    result = engine.run()
    assert result.exit_code == EXIT_COMPLETE
    assert active["max"] == 1
    assert order == ["Alice", "Bob"]


# ---------------------------------------------------------------------------
# Processing Gate admission, draining and settling
# ---------------------------------------------------------------------------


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


def test_gate_hostile_drains_two_groups_and_requires_fresh_settling(tmp_path):
    tool = FakeRecordingTool()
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
    wrapper = ScheduledTool(
        tool,
        expected_overlap=2,
        slow={"Alice": 0.15, "Bob": 0.15, "Carol": 0.01},
        block={"Alice": threading.Event(), "Bob": threading.Event()},
    )
    folder, dirs = make_day(tmp_path, ("Alice", "Bob", "Carol"))
    for person in ("Alice", "Bob", "Carol"):
        add_reencode_clip(dirs[person], person, tool)
    engine = make_engine(
        folder, tool, wrapper, [nv_h265(), amd_h265()], gate=gate
    )
    thread, box = run_in_thread(engine)
    try:
        assert wait_for(
            lambda: {"Alice", "Bob"}.issubset(wrapper.encode_started), 5.0
        ), wrapper.encode_started
        # The machine turns hostile while Alice and Bob build.
        state["count"] = 3
        clock.advance(5)
        assert wait_for(lambda: gate.state == "finishing then holding", 3.0)
        # Light readings while draining earn no settling credit.
        state["count"] = 0
        clock.advance(50)
        time.sleep(0.05)
        assert gate.state == "finishing then holding"
        assert "Carol" not in wrapper.encode_started
        # Let both admitted groups finish; no new group starts during drain.
        wrapper.block["Alice"].set()
        wrapper.block["Bob"].set()
        assert wait_for(lambda: "Carol" not in wrapper.encode_started and gate.state == "held", 5.0)
        # Fresh settling: light does not admit Carol until the stretch passes.
        clock.advance(1)
        assert wait_for(lambda: gate.state == "opened", 3.0)
        assert "Carol" not in wrapper.encode_started
        clock.advance(2)
        assert wait_for(lambda: "Carol" in wrapper.encode_started, 5.0)
        thread.join(timeout=10.0)
        assert not thread.is_alive()
        assert box["result"].exit_code == EXIT_COMPLETE
        assert (folder / "Alice_20260105_231500.mp4").is_file()
        assert (folder / "Bob_20260105_231500.mp4").is_file()
        assert (folder / "Carol_20260105_231500.mp4").is_file()
    finally:
        wrapper.block["Alice"].set()
        wrapper.block["Bob"].set()
        thread.join(timeout=5.0)


# ---------------------------------------------------------------------------
# Disk accounting, repair reserve, disk stop and reboot stop
# ---------------------------------------------------------------------------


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


def test_repair_reserve_growth_counts_other_active_groups(tmp_path):
    tool = FakeRecordingTool()

    class SurveyTool(ScheduledTool):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.seen_sources = set()

        def __call__(self, command):
            if not is_hw_encode(command):
                joined = " ".join(str(p) for p in command)
                for name in ("Alice", "Bob"):
                    if name in joined and (folder / name).exists():
                        self.seen_sources.add(name)
                if len(self.seen_sources) == 1:
                    # Wait until the other worker has also reached its survey.
                    wait_for(lambda: len(self.seen_sources) >= 2, 3.0)
            return super().__call__(command)

    wrapper = SurveyTool(tool)
    folder, dirs = make_day(tmp_path, ("Alice", "Bob"))
    for person in ("Alice", "Bob"):
        add_reencode_clip(dirs[person], person, tool, content=b"x" * 2000)
    # Mark Alice's Clip damaged without scripting any cut: if the repair reserve
    # is refused, no cut command may run either.
    alice_path = str(dirs["Alice"] / "Alice_260105_231500.mp4")
    tool.damaged_clips.add(alice_path)
    tool.prefixes[alice_path] = 5.0
    tool.declared[alice_path] = 10.0
    tool.cut_plan[alice_path] = [(150, 5.0)]
    # Base reservations: 2 * 2000 per group = 8000. Floor 1000. Free 10900
    # leaves 1900 extra, enough for neither group's 2000-byte repair reserve
    # while the other is still reserved.
    drive = MutableDrive(10900)
    engine = make_engine(
        folder,
        tool,
        wrapper,
        [nv_h265(), amd_h265()],
        free_space=drive,
        disk_warn_bytes=1000,
        disk_stop_bytes=100,
    )
    result = engine.run()
    assert result.exit_code == EXIT_STOPPED
    assert "not enough disk room to repair" in (result.reason or "")
    assert not (folder / "Alice_20260105_231500.mp4").exists()
    assert not (folder / "Bob_20260105_231500.mp4").exists()
    assert Path(alice_path).is_file()
    cuts = [
        cmd
        for cmd in tool.commands
        if "-f" in cmd and cmd[cmd.index("-f") + 1] == "segment"
    ]
    assert cuts == []


def test_reservation_does_not_double_count_bytes_already_on_disk(tmp_path):
    from core import hardware_parallel

    folder = tmp_path / "day"
    folder.mkdir()
    token = "abc12345"
    reservation = hardware_parallel.DiskReservation(
        group_index=0,
        token=token,
        note_dir=str(tmp_path / "no-note-dir"),
        base_peaks={hardware_parallel._volume_key(str(folder)): 1000},
        day_volume=hardware_parallel._volume_key(str(folder)),
    )
    scratch = folder / f"{TEMP_PREFIX}{token}-part.mp4"
    scratch.write_bytes(b"x" * 400)
    volume = hardware_parallel._volume_key(str(folder))
    # Free space already reflects these 400 bytes, so future growth is 600.
    assert reservation.future_growth(volume, str(folder)) == 600
    # Repair reserve adds on top, still net of bytes already on disk.
    reservation.repair_reserve = 100
    assert reservation.future_growth(volume, str(folder)) == 700
    scratch.write_bytes(b"x" * 900)
    assert reservation.future_growth(volume, str(folder)) == 200
    scratch.write_bytes(b"x" * 1200)
    assert reservation.future_growth(volume, str(folder)) == 0


def test_disk_stop_while_two_groups_build_stops_writes_and_publishes_nothing(tmp_path):
    tool = FakeRecordingTool()
    release = threading.Event()
    supervisor = FakeSupervisor(release)
    wrapper = ScheduledTool(tool, expected_overlap=2, block={"Alice": release, "Bob": release})
    folder, dirs = make_day(tmp_path, ("Alice", "Bob"))
    for person in ("Alice", "Bob"):
        add_reencode_clip(dirs[person], person, tool)
    drive = MutableDrive(10 ** 9)
    # Keep an unrelated scratch file to prove only our own attempt scratch goes.
    unrelated = folder / (TEMP_PREFIX + "other-run-keep.tmp")
    unrelated.write_bytes(b"other scratch")
    engine = make_engine(
        folder,
        tool,
        wrapper,
        [nv_h265(), amd_h265()],
        free_space=drive,
        disk_warn_bytes=1000,
        disk_stop_bytes=100,
        supervisor=supervisor,
    )
    thread, box = run_in_thread(engine)
    try:
        assert wait_for(lambda: {"Alice", "Bob"}.issubset(wrapper.encode_started), 5.0)
        drive.set(500)  # below the recording floor while both build
        assert wait_for(lambda: not thread.is_alive(), 6.0)
        result = box["result"]
        assert result.exit_code == EXIT_STOPPED
        assert supervisor.shutdown_calls >= 1
        assert not (folder / "Alice_20260105_231500.mp4").exists()
        assert not (folder / "Bob_20260105_231500.mp4").exists()
        assert unrelated.read_bytes() == b"other scratch"
        # Only positively owned attempt scratch (if any) is removed: the
        # unrelated scratch stayed and no Originals were recycled or lost.
        assert dirs["Alice"].joinpath("Alice_260105_231500.mp4").is_file()
        assert dirs["Bob"].joinpath("Bob_260105_231500.mp4").is_file()
    finally:
        release.set()
        thread.join(timeout=5.0)


def test_reboot_stop_while_two_groups_build_prevents_publication_and_keeps_scratch(
    tmp_path,
):
    tool = FakeRecordingTool()
    release = threading.Event()
    supervisor = FakeSupervisor(release)
    wrapper = ScheduledTool(
        tool, expected_overlap=2, block={"Alice": release, "Bob": release}
    )
    folder, dirs = make_day(tmp_path, ("Alice", "Bob"))
    for person in ("Alice", "Bob"):
        add_reencode_clip(dirs[person], person, tool)
    unrelated = folder / (TEMP_PREFIX + "other-run-keep.tmp")
    unrelated.write_bytes(b"other scratch")
    stopping = {"now": False}
    engine = make_engine(
        folder,
        tool,
        wrapper,
        [nv_h265(), amd_h265()],
        free_space=lambda _f: 10 ** 13,
        supervisor=supervisor,
        stop_requested=lambda: stopping["now"],
    )
    thread, box = run_in_thread(engine)
    try:
        assert wait_for(lambda: {"Alice", "Bob"}.issubset(wrapper.encode_started), 5.0)
        stopping["now"] = True
        assert wait_for(lambda: not thread.is_alive(), 6.0)
        result = box["result"]
        assert result.exit_code == EXIT_STOPPED
        assert supervisor.shutdown_calls >= 1
        assert not (folder / "Alice_20260105_231500.mp4").exists()
        assert not (folder / "Bob_20260105_231500.mp4").exists()
        assert unrelated.read_bytes() == b"other scratch"
        notes = note_lines(folder)
        assert not any(line.startswith(("FIXED", "MERGED", "COMPLETE")) for line in notes)
        assert dirs["Alice"].joinpath("Alice_260105_231500.mp4").is_file()
        assert dirs["Bob"].joinpath("Bob_260105_231500.mp4").is_file()
    finally:
        release.set()
        thread.join(timeout=5.0)
