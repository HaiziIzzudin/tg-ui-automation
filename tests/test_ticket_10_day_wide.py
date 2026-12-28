"""Ticket 19-10: day-wide queue, rotating turns and as-ready finishing."""

import threading
import time
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from core import capacity_profile as cp
from core import clip_normalizer
from core import recording_exclusion
from core import test_seam
from core import ultra_parallel as up
from core import ultra_process as proc
from test_cleanup_engine import FakeBin, note_lines
from test_single_device_run import make_target
from test_ultra_process import (
    FakeEnvironment,
    FakeSupervisor,
    add_clip,
    make_day,
    make_engine,
    make_snapshot,
    target_key_for,
)
from test_ultra_staging import ConcatAwareTool
import daily_cleanup


@pytest.fixture(autouse=True)
def quiet(monkeypatch, tmp_path):
    log_path = tmp_path / "cleanup.log"
    monkeypatch.setattr(daily_cleanup, "log_file_path", lambda: str(log_path))
    monkeypatch.setenv("CLEANUP_GATE", "off")
    monkeypatch.setenv("CLEANUP_CAPACITY_ROOT", str(tmp_path / "capacity-profile"))
    root = __import__("logging").getLogger()
    saved = list(root.handlers)
    saved_level = root.level
    root.handlers = []
    yield
    for handler in list(root.handlers):
        handler.close()
    root.handlers = saved
    root.setLevel(saved_level)


def dual_snapshot(boxes=("wide", "square"), total_slots=2):
    shape = {"wide": clip_normalizer.LANDSCAPE, "square": clip_normalizer.SQUARE, "portrait": clip_normalizer.PORTRAIT}
    targets = [make_target("hevc_nvenc", box=shape[box]) for box in boxes]
    adapter = cp.adapter_key(targets[0].adapter.identity)
    slot_map = {}
    for target in targets:
        key = target_key_for(target)
        slot_map[key] = slot_map.get(key, 0) + 1
    return make_snapshot(
        targets,
        total_slots=total_slots,
        adapter_slots={adapter: total_slots},
        target_slots=slot_map,
    )


def run_in_thread(day_folder, tool, snapshot, runner, shape, bin_box, supervisor):
    recording_exclusion.enroll_recording_root(str(day_folder.parent))
    holder = {}

    def engine_factory(folder, snap, boundary, env):
        holder["boundary"] = boundary
        engine = make_engine(
            folder,
            tool,
            runner,
            shape,
            snapshot.targets[sorted(snapshot.targets)[0]].target,
            boundary,
            supervisor,
            bin_box,
        )
        return proc.EngineBundle(engine=engine, shutdown=lambda: (True, ""))

    env = FakeEnvironment(snapshot, engine_factory=engine_factory)
    request = up.UltraRequest(action="process", day_folder=str(day_folder))
    result = {}

    def work():
        result["code"] = proc.run_process(
            request, emit=lambda _line: None, environment=env
        )

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    return thread, result, holder, day_folder


class BlockingTool:
    def __init__(
        self,
        inner,
        blocked_prefix,
        started,
        release,
        *,
        fail_when_released=False,
    ):
        self.inner = inner
        self.blocked_prefix = blocked_prefix
        self.started = started
        self.release = release
        self.fail_when_released = fail_when_released
        self.lock = threading.Lock()
        self.started_sources = []

    def shape(self, tool_path, path):
        with self.lock:
            return self.inner.shape(tool_path, path)

    @staticmethod
    def _is_video(command):
        return (
            "-c:v" in command
            and command[command.index("-c:v") + 1]
            not in ("copy",)
        )

    @staticmethod
    def _source(command):
        if "-i" not in command:
            return ""
        return command[command.index("-i") + 1]

    def __call__(self, command):
        command = list(command)
        if self._is_video(command):
            source = self._source(command)
            if Path(source).name.startswith(self.blocked_prefix):
                with self.lock:
                    self.started_sources.append(Path(source).name)
                self.started.set()
                assert self.release.wait(timeout=10.0), "blocked encode not released"
                if self.fail_when_released:
                    return test_seam.LegacyCommandOutcome(1, "hardware failure")
        with self.lock:
            return self.inner(command)


def wait_until(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def day_note_text(folder):
    return "\n".join(note_lines(folder))


def test_independent_short_multi_unit_group_finishes_before_blocked_long_group(
    tmp_path,
):
    tool = ConcatAwareTool()
    folder, dirs = make_day(tmp_path, people=("Alif", "Bilal"))
    a1 = add_clip(dirs["Alif"], "Alif", tool, minute=0, frames=90, seconds=3.0)
    a2 = add_clip(dirs["Alif"], "Alif", tool, minute=2, frames=90, seconds=3.0)
    tool.shapes[str(a1)] = clip_normalizer.PictureShape(1280, 720)
    tool.shapes[str(a2)] = clip_normalizer.PictureShape(720, 1280)
    b1 = add_clip(dirs["Bilal"], "Bilal", tool, minute=0, frames=90, seconds=3.0)
    b2 = add_clip(dirs["Bilal"], "Bilal", tool, minute=2, frames=90, seconds=3.0)
    snapshot = dual_snapshot(("wide", "square"), total_slots=2)
    started = threading.Event()
    release = threading.Event()
    blocker = BlockingTool(tool, a1.name, started, release)
    bin_box = FakeBin()
    supervisor = FakeSupervisor(release=release)
    thread, result, holder, folder = run_in_thread(
        folder, tool, snapshot, blocker, blocker.shape, bin_box, supervisor
    )
    assert started.wait(timeout=10.0)
    bilal_final = folder / "Bilal_20260105_210000.mp4"
    assert wait_until(
        lambda: bilal_final.is_file()
        and "MERGED" in day_note_text(folder)
        and not b1.exists()
        and not b2.exists()
    ), day_note_text(folder)
    assert not (folder / "Alif_20260105_210000.mp4").exists()
    assert a1.exists() and a2.exists()
    release.set()
    thread.join(timeout=20.0)
    assert not thread.is_alive()
    assert result["code"] == 0
    assert (folder / "Alif_20260105_210000.mp4").is_file()
    assert holder["boundary"].active_children == 0
    assert holder["boundary"].peak_children <= holder["boundary"].max_production_children
    assert holder["boundary"].peak_nonvideo <= holder["boundary"].non_video_slots


def test_copy_only_group_finishes_while_the_only_video_slot_is_blocked(tmp_path):
    tool = ConcatAwareTool()
    folder, dirs = make_day(tmp_path, people=("Alif", "Bilal"))
    a1 = add_clip(dirs["Alif"], "Alif", tool, minute=0, frames=90, seconds=3.0)
    a2 = add_clip(dirs["Alif"], "Alif", tool, minute=2, frames=90, seconds=3.0)
    tool.shapes[str(a1)] = clip_normalizer.PictureShape(1280, 720)
    tool.shapes[str(a2)] = clip_normalizer.PictureShape(720, 1280)
    b = add_clip(dirs["Bilal"], "Bilal", tool, minute=0, frames=90, seconds=3.0)
    square = make_target("hevc_nvenc", box=clip_normalizer.SQUARE)
    adapter = cp.adapter_key(square.adapter.identity)
    key = target_key_for(square)
    snapshot = make_snapshot(
        [square],
        total_slots=1,
        adapter_slots={adapter: 1},
        target_slots={key: 1},
    )
    started = threading.Event()
    release = threading.Event()
    blocker = BlockingTool(tool, a1.name, started, release)
    bin_box = FakeBin()
    supervisor = FakeSupervisor(release=release)
    thread, result, holder, folder = run_in_thread(
        folder, tool, snapshot, blocker, blocker.shape, bin_box, supervisor
    )
    assert started.wait(timeout=10.0)
    bilal_final = folder / "Bilal_20260105_210000.mp4"
    assert wait_until(
        lambda: bilal_final.is_file()
        and "FIXED" in day_note_text(folder)
        and not b.exists()
    ), day_note_text(folder)
    assert holder["boundary"].peak_video == 1
    release.set()
    thread.join(timeout=20.0)
    assert not thread.is_alive()
    assert result["code"] == 0
    assert (folder / "Alif_20260105_210000.mp4").is_file()
    assert holder["boundary"].active_children == 0


def test_failed_long_group_does_not_hold_the_healthy_group(tmp_path):
    tool = ConcatAwareTool()
    folder, dirs = make_day(tmp_path, people=("Alif", "Bilal"))
    a1 = add_clip(dirs["Alif"], "Alif", tool, minute=0, frames=90, seconds=3.0)
    a2 = add_clip(dirs["Alif"], "Alif", tool, minute=2, frames=90, seconds=3.0)
    tool.shapes[str(a1)] = clip_normalizer.PictureShape(1280, 720)
    tool.shapes[str(a2)] = clip_normalizer.PictureShape(720, 1280)
    b1 = add_clip(dirs["Bilal"], "Bilal", tool, minute=0, frames=90, seconds=3.0)
    b2 = add_clip(dirs["Bilal"], "Bilal", tool, minute=2, frames=90, seconds=3.0)
    snapshot = dual_snapshot(("wide", "square"), total_slots=2)
    started = threading.Event()
    release = threading.Event()
    blocker = BlockingTool(
        tool, a1.name, started, release, fail_when_released=True
    )
    bin_box = FakeBin()
    supervisor = FakeSupervisor(release=release)
    thread, result, holder, folder = run_in_thread(
        folder, tool, snapshot, blocker, blocker.shape, bin_box, supervisor
    )
    assert started.wait(timeout=10.0)
    bilal_final = folder / "Bilal_20260105_210000.mp4"
    assert wait_until(
        lambda: bilal_final.is_file()
        and "MERGED" in day_note_text(folder)
        and not b1.exists()
        and not b2.exists()
    ), day_note_text(folder)
    release.set()
    thread.join(timeout=20.0)
    assert not thread.is_alive()
    assert a1.exists() and a2.exists()
    assert not (folder / "Alif_20260105_210000.mp4").exists()
    assert result["code"] != 0
    assert holder["boundary"].active_children == 0


class PublisherStallTool:
    """Stall the top-level final-name proof of one group only."""

    def __init__(self, inner, final_path, stalled, release, join_event=None):
        self.inner = inner
        self.final_path = str(final_path)
        self.stalled = stalled
        self.release = release
        self.join_event = join_event
        self.lock = threading.Lock()

    def shape(self, tool_path, path):
        with self.lock:
            return self.inner.shape(tool_path, path)

    def __call__(self, command):
        command = list(command)
        if (
            self.join_event is not None
            and "-f" in command
            and command[command.index("-f") + 1] == "concat"
        ):
            self.join_event.set()
        if self.final_path in command and "-i" in command:
            index = command.index("-i")
            if index + 1 < len(command) and command[index + 1] == self.final_path:
                self.stalled.set()
                assert self.release.wait(timeout=10.0)
        with self.lock:
            return self.inner(command)


def test_stalled_publisher_does_not_stop_unrelated_dispatch_and_join(tmp_path):
    tool = ConcatAwareTool()
    folder, dirs = make_day(tmp_path, people=("Alif", "Bilal"))
    # Alif is a copy-only wide group; Bilal is a two-Unit wide group.
    a = add_clip(dirs["Alif"], "Alif", tool, minute=0, frames=90, seconds=3.0)
    b1 = add_clip(dirs["Bilal"], "Bilal", tool, minute=0, frames=90, seconds=3.0)
    b2 = add_clip(dirs["Bilal"], "Bilal", tool, minute=2, frames=90, seconds=3.0)
    target = make_target("hevc_nvenc", box=clip_normalizer.LANDSCAPE)
    adapter = cp.adapter_key(target.adapter.identity)
    key = target_key_for(target)
    snapshot = make_snapshot(
        [target, target],
        total_slots=2,
        adapter_slots={adapter: 2},
        target_slots={key: 2},
    )
    alif_final = folder / "Alif_20260105_210000.mp4"
    stalled = threading.Event()
    release = threading.Event()
    join_seen = threading.Event()
    runner = PublisherStallTool(tool, alif_final, stalled, release, join_seen)
    bin_box = FakeBin()
    supervisor = FakeSupervisor()
    thread, result, holder, folder = run_in_thread(
        folder, tool, snapshot, runner, runner.shape, bin_box, supervisor
    )
    assert stalled.wait(timeout=10.0), "publisher never reached Alif final proof"
    # While the publisher is blocked in Alif's proof, Bilal's encode and join
    # continue under the reviewed limits.
    assert join_seen.wait(timeout=10.0), "unrelated group did not dispatch and join"
    assert not (folder / "Bilal_20260105_210000.mp4").exists()
    assert holder["boundary"].peak_children <= holder["boundary"].max_production_children
    release.set()
    thread.join(timeout=20.0)
    assert not thread.is_alive()
    assert result["code"] == 0
    assert alif_final.is_file()
    assert (folder / "Bilal_20260105_210000.mp4").is_file()
    text = day_note_text(folder)
    assert "FIXED" in text and "MERGED" in text
    assert not a.exists() and not b1.exists() and not b2.exists()
    assert holder["boundary"].active_children == 0


def test_conflicting_source_folder_serializes_while_unrelated_group_finishes(tmp_path):
    tool = ConcatAwareTool()
    folder = tmp_path / "Clips-20260105"
    folder.mkdir()
    shared = folder / "Shared"
    shared.mkdir()
    cara_dir = folder / "Cara"
    cara_dir.mkdir()
    a1 = add_clip(shared, "Alif", tool, minute=0, frames=90, seconds=3.0)
    a2 = add_clip(shared, "Alif", tool, minute=2, frames=90, seconds=3.0)
    tool.shapes[str(a1)] = clip_normalizer.PictureShape(1280, 720)
    tool.shapes[str(a2)] = clip_normalizer.PictureShape(720, 1280)
    b = add_clip(shared, "Bilal", tool, minute=0, frames=90, seconds=3.0)
    c = add_clip(cara_dir, "Cara", tool, minute=0, frames=90, seconds=3.0)
    snapshot = dual_snapshot(("wide", "square"), total_slots=2)
    started = threading.Event()
    release = threading.Event()
    blocker = BlockingTool(tool, a1.name, started, release)
    bin_box = FakeBin()
    supervisor = FakeSupervisor(release=release)
    thread, result, holder, folder = run_in_thread(
        folder, tool, snapshot, blocker, blocker.shape, bin_box, supervisor
    )
    assert started.wait(timeout=10.0)
    cara_final = folder / "Cara_20260105_210000.mp4"
    alif_final = folder / "Alif_20260105_210000.mp4"
    bilal_final = folder / "Bilal_20260105_210000.mp4"
    # Cara has no overlapping claim and finishes while Alif is still open.
    assert wait_until(
        lambda: cara_final.is_file()
        and "FIXED" in day_note_text(folder)
        and not c.exists()
    ), day_note_text(folder)
    # Bilal shares the physical source folder and must not have run yet.
    assert b.exists()
    assert not bilal_final.exists()
    release.set()
    thread.join(timeout=20.0)
    assert not thread.is_alive()
    assert result["code"] == 0
    assert alif_final.is_file() and bilal_final.is_file()
    assert not a1.exists() and not a2.exists() and not b.exists()
    assert holder["boundary"].active_children == 0
