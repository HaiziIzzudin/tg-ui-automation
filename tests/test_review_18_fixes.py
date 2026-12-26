"""Regression tests for the 18-cleanup-hardware-encoding review findings."""

import logging
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

import daily_cleanup
from core import cleanup_engine, hardware_encoding as hw, hardware_parallel, promotion_record
from core import handoff, tool_supervisor
from core.cleanup_engine import DAY_NOTE_NAME, EXIT_COMPLETE, EXIT_STOPPED, TEMP_PREFIX
from core.test_seam import LegacyCommandOutcome
from core.tool_supervisor import ToolSupervisor
from test_cleanup_engine import FakeRecordingTool, note_lines, write_clip
from test_hardware_encoding import (
    EncodeSpec,
    FakeProbe,
    FakeTool,
    amd_inventory,
    combined_inventory,
    intel_inventory,
    make_probe,
    nvidia_inventory,
    ready_readiness,
    patch_ordinary_checks,
)
from test_parallel_cleanup import (
    ScheduledTool,
    add_reencode_clip,
    amd_h265,
    make_day,
    make_engine as make_hardware_engine,
    nv_h265,
)
from test_hardware_retry import make_engine as make_retry_engine
from test_single_device_run import DAY_FILE_NAME, DAY_FOLDER_NAME, make_target, ready_index_check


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


def wait_for(predicate, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


# ---------------------------------------------------------------------------
# 1. Held promotion paths are enforced in planning and stray handling
# ---------------------------------------------------------------------------


def seed_conflicting_record(day_folder, tool, *, person="Alice"):
    person_dir = day_folder / person
    person_dir.mkdir(exist_ok=True)
    clip_name = f"{person}_260105_231500.mp4"
    clip = write_clip(person_dir, clip_name, tool)
    staged = person_dir / (
        TEMP_PREFIX + "seed-" + f"{person}_20260105_231500.mp4"
    )
    staged.write_bytes(b"staged day bytes")
    record = promotion_record.bind_promotion_record(
        day_folder=str(day_folder),
        person=person,
        staged_path=str(staged),
        final_path=str(day_folder / f"{person}_20260105_231500.mp4"),
        originals=promotion_record.freeze_originals(
            str(day_folder), [str(clip)]
        ),
        record_kind="FIXED",
        record_detail="single-clip, 10.0 seconds",
        token=f"conflict-{person}",
    )
    promotion_record.append_promotion_record(str(day_folder), record)
    staged.unlink()
    return clip, person_dir


def test_hardware_only_refuses_held_promotion_group_without_encoding(tmp_path):
    tool = FakeRecordingTool()
    wrapper = type(
        "Spy",
        (),
        {
            "__init__": lambda self: setattr(self, "commands", []),
            "__call__": lambda self, command: (
                self.commands.append(list(command)) or tool(command)
            ),
        },
    )()
    folder, _dirs = make_day(tmp_path, ())
    seed_conflicting_record(folder, tool)
    engine = make_hardware_engine(folder, tool, wrapper, [nv_h265()])
    result = engine.run()
    assert result.exit_code == EXIT_STOPPED
    assert wrapper.commands == []
    assert (folder / "Alice" / "Alice_260105_231500.mp4").is_file()
    assert not (folder / DAY_FILE_NAME).exists()


def test_ordinary_stray_park_does_not_move_a_held_promotion_path(tmp_path):
    tool = FakeRecordingTool()
    folder, _dirs = make_day(tmp_path, ())
    seed_conflicting_record(folder, tool)
    final = folder / "Alice_20260105_231500.mp4"
    final.write_bytes(b"conflicting final")
    tool.media[str(final)] = (300, 10.0)
    tool.converted[str(final)] = 300
    bin_folder = tmp_path / "recycle-bin"
    bin_folder.mkdir()
    engine = cleanup_engine.DayCleanup(
        str(folder),
        tool_path="ffmpeg",
        runner=tool,
        shape_reader=tool.shape,
        index_check=ready_index_check,
        recycle=lambda path: __import__("shutil").move(str(path), str(bin_folder / Path(path).name)),
        recycle_probe=lambda: None,
        free_space_bytes=lambda _f: 10 ** 13,
        disk_warn_bytes=1000,
        disk_stop_bytes=100,
        clock=lambda: 0.0,
        sleep=lambda _s: None,
        growth_check_seconds=0.0,
        wait_poll_seconds=0.05,
        max_wait_seconds=1.0,
        stray_day_file="park-and-rebuild",
        mutation_guard=None,
    )
    result = engine.run()
    assert result.exit_code == EXIT_STOPPED
    assert final.is_file() and final.read_bytes() == b"conflicting final"
    assert not list(folder.glob(TEMP_PREFIX + "Alice_20260105_231500.mp4"))


# ---------------------------------------------------------------------------
# 2. Owned-tool probe supervision and cancellable busy re-probe
# ---------------------------------------------------------------------------


class SpySupervisor:
    def __init__(self):
        self.commands = []
        self.stopping = False
        self.shutdown_calls = 0
        self.shutdown_ok = True

    def spawn(self, command, **kwargs):
        import subprocess

        self.commands.append(list(command))
        return subprocess.Popen(list(command), **kwargs)

    def shutdown_and_confirm(self):
        self.shutdown_calls += 1
        self.stopping = True
        return self.shutdown_ok, "" if self.shutdown_ok else "still alive"


def test_hardware_probe_commands_go_through_supervisor_spawn():
    supervisor = SpySupervisor()
    probe = hw.HardwareProbe(
        tool_path=sys.executable,
        discover=lambda: hw.RawInventory(problems=("no adapters",)),
        supervisor=supervisor,
    )
    readiness = probe.check(pin="hevc_nvenc")
    assert readiness.ready is False
    assert supervisor.commands
    assert "-hide_banner" in supervisor.commands[0]


def test_check_mode_passes_supervisor_and_confirms_shutdown(monkeypatch):
    patch_ordinary_checks(monkeypatch)
    created = []

    class SpyToolSupervisor(SpySupervisor):
        shutdown_ok = True

        def __init__(self):
            super().__init__()
            self.shutdown_ok = type(self).shutdown_ok
            created.append(self)

    seen = {}

    def fake_probe(tool_path, supervisor=None):
        seen["supervisor"] = supervisor
        return FakeProbe(ready_readiness())

    monkeypatch.setattr(daily_cleanup, "ToolSupervisor", SpyToolSupervisor)
    monkeypatch.setattr(daily_cleanup, "hardware_probe", fake_probe)
    assert daily_cleanup.main(["--check", "--hardware-only"]) == EXIT_COMPLETE
    assert seen["supervisor"] is created[-1]
    assert created[-1].shutdown_calls == 1

    SpyToolSupervisor.shutdown_ok = False
    try:
        assert daily_cleanup.main(["--check", "--hardware-only"]) == EXIT_STOPPED
    finally:
        SpyToolSupervisor.shutdown_ok = True


def test_busy_reprobe_cooldown_is_cancellable_before_probing(tmp_path):
    inventory = nvidia_inventory()
    tool = FakeTool()
    tool.script("hevc_nvenc", "-gpu 0", EncodeSpec())
    stop_event = threading.Event()
    probe = hw.HardwareProbe(
        tool_path="ffmpeg",
        runner=tool.runner,
        discover=lambda: inventory,
        sleep=lambda _seconds: stop_event.set(),
        executable_identity=lambda _p: "tool|1",
        work_dir=str(tmp_path),
    )
    target = make_target("hevc_nvenc", inventory=inventory)
    assert probe.reprobe_busy(target, stop_event=stop_event) is None
    assert tool.encode_calls == []


def test_busy_reprobe_thread_is_stopped_and_joined_on_stop(tmp_path):
    tool = FakeRecordingTool()
    release_bob = threading.Event()
    blocking = ScheduledTool(tool, block={"Bob": release_bob})
    failing = FailingBusyTool(blocking)
    folder, dirs = make_day(tmp_path, ("Alice", "Bob"))
    for person in ("Alice", "Bob"):
        add_reencode_clip(dirs[person], person, tool)
    started = threading.Event()
    stop_seen = threading.Event()
    names = []

    def reprobe(target, stop_event=None):
        names.append(threading.current_thread().name)
        started.set()
        if stop_event is not None:
            stop_event.wait(timeout=30.0)
            stop_seen.set()
        return None

    stopping = {"now": False}
    engine = make_retry_engine(
        folder,
        tool,
        failing,
        [nv_h265(), amd_h265()],
        hardware_reprobe=reprobe,
        stop_requested=lambda: stopping["now"],
    )
    box = {}
    thread = threading.Thread(
        target=lambda: box.setdefault("result", engine.run()), daemon=True
    )
    thread.start()
    try:
        assert started.wait(timeout=8.0)
        stopping["now"] = True
        release_bob.set()
        thread.join(timeout=3.0)
        assert not thread.is_alive()
        assert stop_seen.is_set()
        assert box["result"].exit_code == EXIT_STOPPED
        assert len(names) == 1
    finally:
        stopping["now"] = True
        release_bob.set()
        thread.join(timeout=3.0)


class FailingBusyTool:
    def __init__(self, tool):
        self.tool = tool

    def __call__(self, command):
        if "-c:v" in command:
            encoder = command[command.index("-c:v") + 1]
            if encoder == "hevc_nvenc":
                return LegacyCommandOutcome(1, "device busy: session is busy")
        return self.tool(command)


# ---------------------------------------------------------------------------
# 3. Child is placed in the job before it can run
# ---------------------------------------------------------------------------


def test_tool_supervisor_assigns_job_before_resuming_child(monkeypatch):
    events = []

    class FakeJob:
        def place(self, pid):
            events.append(("place", pid))

        def terminate(self):
            events.append(("terminate", None))

        def close(self):
            events.append(("close", None))

    original_resume = tool_supervisor._resume_process_threads

    def recording_resume(pid):
        events.append(("resume", pid))
        return original_resume(pid)

    monkeypatch.setattr(tool_supervisor, "_resume_process_threads", recording_resume)
    supervisor = ToolSupervisor(job_factory=lambda: FakeJob())
    child = supervisor.spawn(
        [sys.executable, "-c", "print('child-ran')"],
        stdout=__import__("subprocess").PIPE,
    )
    output, _ = child.communicate(timeout=10.0)
    assert b"child-ran" in output
    kinds = [kind for kind, _pid in events]
    assert kinds.index("place") < kinds.index("resume")
    assert kinds[0] == "place"
    assert all(
        pid is None or pid == child.pid
        for kind, pid in events
        if kind in ("place", "resume")
    )


# ---------------------------------------------------------------------------
# 4. Every relevant volume is checked; retry leftovers stay accounted
# ---------------------------------------------------------------------------


def test_candidate_disk_check_refuses_when_scratch_volume_is_below_floor(
    tmp_path, monkeypatch
):
    tool = FakeRecordingTool()
    wrapper = _recording_runner(tool)
    folder, dirs = make_day(tmp_path, ("Alice",))
    add_reencode_clip(dirs["Alice"], "Alice", tool)
    scratch_root = tmp_path / "scratchroot"
    scratch_root.mkdir()
    monkeypatch.setattr(
        hardware_parallel.tempfile, "gettempdir", lambda: str(scratch_root)
    )
    real_volume_key = hardware_parallel._volume_key

    def fake_volume_key(path):
        if "scratchroot" in str(path):
            return "Z:"
        return "D:"

    monkeypatch.setattr(hardware_parallel, "_volume_key", fake_volume_key)

    def free_space(path):
        if "scratchroot" in str(path):
            return 10
        return 10 ** 13

    engine = make_hardware_engine(
        folder,
        tool,
        wrapper,
        [nv_h265()],
        free_space=free_space,
        disk_warn_bytes=1000,
        disk_stop_bytes=100,
    )
    result = engine.run()
    assert result.exit_code == EXIT_STOPPED
    assert any("scratch volume" in message for message in result.messages)
    assert not any(is_hardware_encode(command) for command in wrapper.commands)


def _recording_runner(tool):
    class Recorder:
        def __init__(self):
            self.commands = []

        def __call__(self, command):
            self.commands.append(list(command))
            return tool(command)

    return Recorder()


def is_hardware_encode(command):
    if "-c:v" not in command:
        return False
    encoder = command[command.index("-c:v") + 1]
    return encoder != "copy" and str(encoder).endswith(
        ("_nvenc", "_amf", "_qsv")
    )


def test_disk_reservation_tracks_volumes_and_keeps_retired_leftovers(
    tmp_path, monkeypatch
):
    day_folder = tmp_path / "day"
    day_folder.mkdir()
    note_dir = tmp_path / "scratch" / "note"
    note_dir.mkdir(parents=True)
    monkeypatch.setattr(
        hardware_parallel,
        "_volume_key",
        lambda path: "Z:" if "scratch" in str(path) else "D:",
    )
    reservation = hardware_parallel.DiskReservation(
        group_index=0,
        token="current",
        note_dir=str(note_dir),
        base_peaks={"D:": 4000, "Z:": 100},
        day_volume="D:",
        retired_tokens=["old"],
        retired_note_dirs=[str(tmp_path / "scratch" / "old-note")],
    )
    old_leftover = day_folder / f"{TEMP_PREFIX}old-part.mp4"
    old_leftover.write_bytes(b"x" * 500)
    current = day_folder / f"{TEMP_PREFIX}current-part.mp4"
    current.write_bytes(b"y" * 700)
    note_file = note_dir / "worker-day-note.txt"
    note_file.write_bytes(b"n" * 40)
    # Old failed scratch stays counted on top of the full new peak; it is not
    # subtracted as if the new attempt wrote it.
    assert reservation.future_growth("D:", str(day_folder)) == 3300
    assert reservation.future_growth("Z:", str(day_folder)) == 60
    assert old_leftover.is_file()


# ---------------------------------------------------------------------------
# 5. Replacement attempts still publish and report in group order
# ---------------------------------------------------------------------------


def test_later_group_result_waits_for_earlier_replacement_report(tmp_path):
    tool = FakeRecordingTool()
    release_alice = threading.Event()
    alice_retry_blocked = threading.Event()
    bob_done = threading.Event()

    class OrderedTool:
        def __call__(self, command):
            if is_hardware_encode(command):
                joined = " ".join(str(part) for part in command)
                encoder = command[command.index("-c:v") + 1]
                if "Alice" in joined and encoder == "hevc_qsv":
                    alice_retry_blocked.set()
                    release_alice.wait(timeout=10.0)
                outcome = failing(command)
                if "Bob" in joined and encoder == "hevc_amf":
                    bob_done.set()
                return outcome
            return tool(command)

    failing = FailingAliceNvTool(tool)
    folder, dirs = make_day(tmp_path, ("Alice", "Bob"))
    for person in ("Alice", "Bob"):
        add_reencode_clip(dirs[person], person, tool)
    intel = make_target("hevc_qsv", inventory=intel_inventory())
    engine = make_hardware_engine(
        folder, tool, OrderedTool(), [nv_h265(), amd_h265(), intel]
    )
    box = {}
    thread = threading.Thread(
        target=lambda: box.setdefault("result", engine.run()), daemon=True
    )
    thread.start()
    try:
        assert alice_retry_blocked.wait(timeout=8.0), "Alice retry did not start"
        assert bob_done.wait(timeout=8.0), "Bob's original attempt did not finish"
        # Wait for Bob's original attempt to finish while Alice's replacement
        # is still blocked. Bob's result must stay buffered behind Alice.
        time.sleep(0.25)
        assert not (folder / "Bob_20260105_231500.mp4").exists()
        assert not any(
            "Bob_" in line
            for line in note_lines(folder)
            if line.startswith(("FIXED", "MERGED"))
        )
        release_alice.set()
        thread.join(timeout=10.0)
        assert not thread.is_alive()
        assert box["result"].exit_code == EXIT_COMPLETE, box["result"].reason
        order = [
            line
            for line in note_lines(folder)
            if line.startswith(("FIXED", "MERGED"))
        ]
        assert "Alice" in order[0] and "Bob" in order[1]
    finally:
        release_alice.set()
        thread.join(timeout=5.0)


class FailingAliceNvTool:
    def __init__(self, tool):
        self.tool = tool

    def __call__(self, command):
        if is_hardware_encode(command):
            encoder = command[command.index("-c:v") + 1]
            joined = " ".join(str(part) for part in command)
            if encoder == "hevc_nvenc" and "Alice" in joined:
                return LegacyCommandOutcome(1, "unsupported profile")
        return self.tool(command)


# ---------------------------------------------------------------------------
# 6. Shared probe cache is serialized per physical adapter
# ---------------------------------------------------------------------------


def test_concurrent_probe_checks_never_probe_one_adapter_twice(tmp_path):
    inventory = nvidia_inventory()
    tool = FakeTool()
    tool.script("hevc_nvenc", "-gpu 0", EncodeSpec())
    tool.script("h264_nvenc", "-gpu 0", EncodeSpec())
    lock = threading.Lock()
    active = {"count": 0, "max": 0}

    def runner(command, timeout):
        if "-filter_complex" in command:
            enc = command[command.index("-c:v") + 1]
            if enc in ("hevc_nvenc", "h264_nvenc"):
                with lock:
                    active["count"] += 1
                    active["max"] = max(active["max"], active["count"])
                time.sleep(0.08)
        try:
            return tool.runner(command, timeout)
        finally:
            if "-filter_complex" in command:
                enc = command[command.index("-c:v") + 1]
                if enc in ("hevc_nvenc", "h264_nvenc"):
                    with lock:
                        active["count"] -= 1

    probe = hw.HardwareProbe(
        tool_path="ffmpeg",
        runner=runner,
        discover=lambda: inventory,
        sleep=lambda _s: None,
        executable_identity=lambda _p: "tool|1",
        work_dir=str(tmp_path),
    )
    results = {}
    errors = []

    def check(name):
        try:
            results[name] = probe.check(box=hw.clip_normalizer.SQUARE)
        except Exception as error:  # pragma: no cover - failure detail
            errors.append(error)

    threads = [
        threading.Thread(target=check, args=(name,), daemon=True)
        for name in ("first", "second")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10.0)
    assert not errors
    assert set(results) == {"first", "second"}
    assert all(readiness.ready for readiness in results.values())
    assert active["max"] == 1
    assert len(tool.encode_calls) == 2


# ---------------------------------------------------------------------------
# 7. Safe-stop ack requires matching folder identity when one is supplied
# ---------------------------------------------------------------------------


def test_safe_stop_ack_without_stored_folder_does_not_match_folder(tmp_path):
    folder = tmp_path / "Clips-20260105"
    folder.mkdir()
    identity = handoff.ProcessIdentity(9101, 700.5, "python.exe")
    assert handoff.write_safe_stop_ack(
        "daily_cleanup", identity, directory=str(tmp_path), day_folder=""
    )
    assert handoff.read_safe_stop_ack(
        9101, 700.5, program="daily_cleanup", directory=str(tmp_path)
    )
    assert not handoff.read_safe_stop_ack(
        9101,
        700.5,
        program="daily_cleanup",
        directory=str(tmp_path),
        day_folder=str(folder),
    )


# ---------------------------------------------------------------------------
# 8/9. Vocabulary and glossary
# ---------------------------------------------------------------------------


def test_hardware_parallel_uses_glossary_vocabulary():
    source = (
        Path(__file__).resolve().parent.parent / "core" / "hardware_parallel.py"
    ).read_text(encoding="utf-8")
    assert "job" not in source.casefold()
    assert "class GroupAttempt" in source


def test_context_glossary_defines_hardware_only_terms():
    text = (
        Path(__file__).resolve().parent.parent / "CONTEXT.md"
    ).read_text(encoding="utf-8")
    assert "**Hardware-only**" in text
    assert "**Target**" in text
    assert "**Hardware Group**" in text
    assert "_Avoid_: job, work item" in text
