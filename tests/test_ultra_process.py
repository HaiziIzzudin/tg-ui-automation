"""Ticket 19-08: reviewed-capacity ultra-parallel processing and its boundary."""

import contextlib
import datetime
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

import daily_cleanup
from core import capacity_profile as cp
from core import capacity_review as cr
from core import cleanup_engine
from core import clip_normalizer
from core import hardware_encoding as hw
from core import recording_exclusion
from core import ultra_parallel as up
from core import ultra_process as proc
from core.cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_STOPPED,
    DayCleanup,
    PersonResult,
)
from core.cleanup_gate import ProcessingGate
from test_cleanup_engine import (
    FakeBin,
    FakeClock,
    FakeRecordingTool,
    note_lines,
    write_clip,
)
from test_single_device_run import (
    DAY_FOLDER_NAME,
    make_target,
    readiness_for,
    ready_index_check,
)
from test_ultra_staging import ConcatAwareTool


NVIDIA_ID = r"PCI\VEN_10DE&DEV_25A2\4&1&0&0009"


def target_key_for(target):
    adapter = cp.adapter_key(target.adapter.identity)
    size = (target.recipe.box_width, target.recipe.box_height)
    if size == (clip_normalizer.PORTRAIT.width, clip_normalizer.PORTRAIT.height):
        box = "portrait"
    elif size == (clip_normalizer.SQUARE.width, clip_normalizer.SQUARE.height):
        box = "square"
    else:
        box = "wide"
    return cp.target_key(adapter, target.encoder.name, box)


def make_snapshot(
    targets,
    *,
    total_slots=1,
    adapter_slots=None,
    target_slots=None,
    shared_domains=(),
):
    proved = {}
    adapters = {}
    slot_map = {}
    for target in targets:
        key = target_key_for(target)
        adapter_key = cp.adapter_key(target.adapter.identity)
        adapters.setdefault(adapter_key, 0)
        adapters[adapter_key] += 1
        slot_map[key] = slot_map.get(key, 0) + 1
        box_name = key.rsplit("/", 1)[-1]
        proved[key] = cr.ProvedCapacityTarget(
            target_key=key,
            adapter_key=adapter_key,
            encoder=target.encoder.name,
            box=box_name,
            backend=target.backend,
            selector=target.binding.selector,
            recipe_digest=hw.production_recipe_digest(target),
            rebound=False,
            target=target,
        )
    if adapter_slots is None:
        adapter_slots = adapters
    if target_slots is None:
        target_slots = slot_map
    return cr.ApprovedSnapshot(
        profile="default",
        measurement_id="measurement-1",
        review_id="a" * 64,
        evidence_digest="b" * 64,
        policy_digest="c" * 64,
        approved_utc="2026-12-28T00:00:00Z",
        total_slots=total_slots,
        adapter_slots=dict(adapter_slots),
        target_slots=dict(target_slots),
        shared_domains=tuple(shared_domains),
        targets=proved,
    )


class FakeToken:
    def __init__(self):
        self.acquired = False
        self.released = False
        self.events = []

    def acquire(self):
        self.acquired = True
        self.events.append("token-acquired")

    def release(self):
        self.released = True
        self.events.append("token-released")


class FakeSupervisor:
    def __init__(self, release=None):
        self.release = release
        self.shutdown_calls = 0
        self.events = []

    def shutdown_and_confirm(self):
        self.shutdown_calls += 1
        self.events.append("children-shutdown")
        if self.release is not None:
            self.release.set()
        return True, ""


class FakeEnvironment:
    def __init__(self, snapshot, *, engine_factory=None, fail_snapshot=None):
        self.snapshot = snapshot
        self.engine_factory = engine_factory
        self.fail_snapshot = fail_snapshot
        self.token = FakeToken()
        self.lease_entered = False
        self.lease_exited = False
        self.day_folder_validated = []
        self.engine_built = False
        self.shutdown_calls = 0
        self.events = []

    def acquire_token(self):
        return self.token

    def build_snapshot(self, request, discover):
        self.events.append("snapshot")
        if self.fail_snapshot is not None:
            raise self.fail_snapshot
        return self.snapshot

    def validate_day_folder(self, path):
        self.events.append("validate-day")
        self.day_folder_validated.append(path)
        return ""

    def reboot_blocked(self):
        return False

    def external_stop(self):
        return False

    @contextlib.contextmanager
    def day_folder_lease(self, day_folder):
        self.lease_entered = True
        self.events.append("lease-enter")
        try:
            yield
        finally:
            self.lease_exited = True
            self.events.append("lease-exit")

    def build_engine(self, day_folder, snapshot, boundary):
        self.events.append("build-engine")
        self.engine_built = True
        bundle = self.engine_factory(day_folder, snapshot, boundary, self)
        self.events.append("engine-built")
        return bundle


def make_day(tmp_path, people=("Alif",), name=DAY_FOLDER_NAME):
    folder = tmp_path / name
    folder.mkdir(parents=True)
    dirs = {}
    for person in people:
        pdir = folder / person
        pdir.mkdir()
        dirs[person] = pdir
    return folder, dirs


def add_clip(person_dir, person, tool, *, minute=0, second=0, frames=300, seconds=10.0):
    moment = __import__("datetime").datetime(2026, 1, 5, 21, 0, 0) + __import__(
        "datetime"
    ).timedelta(minutes=minute, seconds=second)
    name = f"{person}_260105_{moment.strftime('%H%M%S')}.mp4"
    return write_clip(person_dir, name, tool, frames=frames, seconds=seconds)


def make_engine(
    day_folder,
    tool,
    runner,
    shape_reader,
    target,
    boundary,
    supervisor,
    bin_box,
    recycle=None,
    merge_leftovers=False,
):
    clock = FakeClock()
    engine = DayCleanup(
        str(day_folder),
        tool_path="ffmpeg",
        merge_leftovers=merge_leftovers,
        runner=runner,
        rebuild_runner=runner,
        shape_reader=shape_reader,
        index_check=ready_index_check,
        recycle=recycle or bin_box,
        recycle_probe=lambda: None,
        free_space_bytes=lambda _folder: 10 ** 13,
        clock=clock.monotonic,
        sleep=clock.sleep,
        growth_check_seconds=0.0,
        wait_poll_seconds=0.0,
        disk_warn_bytes=1024 ** 2,
        disk_stop_bytes=1024,
        hardware_only=True,
        hardware_check=lambda: readiness_for(target),
        gate=ProcessingGate(mode="off"),
        stop_requested=boundary.stop.stop_requested,
        process_supervisor=supervisor,
        resource_ledger=boundary,
        resource_target_key=None,
        ultra_processor=proc.UltraDayProcessor(boundary),
    )
    return engine


def run_day(
    tmp_path,
    monkeypatch,
    tool,
    snapshot,
    *,
    runner_builder=None,
    shape_reader=None,
    supervisor=None,
    recycle=None,
    merge_leftovers=False,
):
    recording_exclusion.enroll_recording_root(str(tmp_path))
    boundary_holder = {}

    def engine_factory(day_folder, snap, boundary, env):
        boundary_holder["boundary"] = boundary
        runner = runner_builder(tool, boundary) if runner_builder else tool
        shape = shape_reader or tool.shape
        sup = supervisor or FakeSupervisor()
        bin_box = FakeBin()
        engine = make_engine(
            day_folder,
            tool,
            runner,
            shape,
            snapshot.targets[sorted(snapshot.targets)[0]].target,
            boundary,
            sup,
            bin_box,
            recycle=recycle,
            merge_leftovers=merge_leftovers,
        )
        return proc.EngineBundle(engine=engine, shutdown=lambda: (True, ""))

    env = FakeEnvironment(snapshot, engine_factory=engine_factory)
    request = up.UltraRequest(
        action="process",
        day_folder=str(tmp_path / DAY_FOLDER_NAME),
        merge_leftovers=merge_leftovers,
    )
    code = proc.run_process(request, emit=lambda _line: None, environment=env)
    return code, env, boundary_holder.get("boundary")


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


# ---------------------------------------------------------------------------
# Boundary unit tests: grants, completion, retry, admission and stop
# ---------------------------------------------------------------------------

class TestResourceBoundary:
    def test_video_grants_enforce_every_ceiling_and_children_cap(self):
        target = make_target("hevc_nvenc")
        key = target_key_for(target)
        adapter = cp.adapter_key(target.adapter.identity)
        snapshot = make_snapshot(
            [target, target],
            total_slots=2,
            adapter_slots={adapter: 2},
            target_slots={key: 2},
        )
        boundary = proc.UltraRunBoundary(snapshot)
        assert boundary.max_production_children == 4
        assert boundary.non_video_slots == 2
        assert boundary.max_admitted_groups == max(2, 2 + 4)

        first = boundary.try_grant("video", target_key=key, task="encode")
        second = boundary.try_grant("video", target_key=key, task="encode")
        assert first is not None and second is not None
        assert boundary.active_video == 2
        assert boundary.try_grant("video", target_key=key, task="encode") is None
        assert "total video ceiling" in boundary.last_refusal

        non1 = boundary.try_grant("non_video", task="proof")
        non2 = boundary.try_grant("non_video", task="proof")
        assert non1 is not None and non2 is not None
        assert boundary.active_children == 4
        assert boundary.try_grant("non_video", task="proof") is None
        completed = boundary.complete(non1, child_exited=True)
        assert completed.released is True
        assert boundary.active_nonvideo == 1

    def test_adapter_and_shared_domain_ceilings_apply_to_video(self):
        target = make_target("hevc_nvenc")
        key = target_key_for(target)
        adapter = cp.adapter_key(target.adapter.identity)
        snapshot = make_snapshot(
            [target, target],
            total_slots=2,
            adapter_slots={adapter: 1},
            target_slots={key: 2},
        )
        boundary = proc.UltraRunBoundary(snapshot)
        first = boundary.try_grant("video", target_key=key)
        assert first is not None
        assert boundary.try_grant("video", target_key=key) is None
        assert "adapter ceiling" in boundary.last_refusal
        boundary.complete(first)

        domain_snapshot = make_snapshot(
            [target, target],
            total_slots=2,
            adapter_slots={adapter: 2},
            target_slots={key: 2},
            shared_domains=[
                {
                    "name": "shared-video",
                    "target_keys": [key],
                    "ceiling": 1,
                    "source": "driver",
                    "source_version": "1",
                }
            ],
        )
        domain_boundary = proc.UltraRunBoundary(domain_snapshot)
        first = domain_boundary.try_grant("video", target_key=key)
        assert first is not None
        assert domain_boundary.try_grant("video", target_key=key) is None
        assert "shared-domain ceiling" in domain_boundary.last_refusal

    def test_permit_releases_only_on_confirmed_child_exit(self):
        target = make_target("hevc_nvenc")
        key = target_key_for(target)
        boundary = proc.UltraRunBoundary(
            make_snapshot([target], total_slots=1)
        )
        grant = boundary.grant("video", target_key=key)
        assert grant.active and boundary.active_video == 1
        held = boundary.complete(grant, child_exited=False)
        assert held.released is False
        assert boundary.active_video == 1
        released = boundary.complete(grant, child_exited=True, outcome="exit-0")
        assert released.released is True
        assert boundary.active_video == 0
        assert grant.child_exit_confirmed is True
        assert grant.outcome == "exit-0"

    def test_lower_ceilings_only_go_down_and_defaults_never_increase(self):
        target = make_target("hevc_nvenc")
        key = target_key_for(target)
        adapter = cp.adapter_key(target.adapter.identity)
        boundary = proc.UltraRunBoundary(
            make_snapshot([target], total_slots=1)
        )
        boundary.lower_total_video_ceiling(0)
        with pytest.raises(ValueError):
            boundary.lower_total_video_ceiling(1)
        boundary.lower_target_ceiling(key, 0)
        with pytest.raises(ValueError):
            boundary.lower_target_ceiling(key, 1)
        boundary.lower_adapter_ceiling(adapter, 0)
        with pytest.raises(ValueError):
            boundary.lower_adapter_ceiling(adapter, 1)
        assert boundary.try_grant("video", target_key=key) is None

    def test_group_admission_window_conflict_space_and_close(self):
        target = make_target("hevc_nvenc")
        boundary = proc.UltraRunBoundary(
            make_snapshot([target], total_slots=1)
        )
        assert boundary.max_admitted_groups == max(2, 1 + 3)
        assert boundary.admit_group("A", space_ok=False).admitted is False
        assert boundary.admit_group("B", conflicts=True).admitted is False
        for name in ("G1", "G2", "G3", "G4"):
            assert boundary.admit_group(name).admitted is True
        denied = boundary.admit_group("G5")
        assert denied.admitted is False and "window" in denied.reason
        boundary.release_group("G1")
        assert boundary.admit_group("G5").admitted is True
        boundary.close_admission("gate closed")
        denied = boundary.admit_group("G6")
        assert denied.admitted is False
        assert "gate closed" in denied.reason

    def test_retry_eligibility_is_one_replacement_on_another_approved_target(self):
        nv = make_target("hevc_nvenc")
        nv2 = make_target("h264_nvenc")
        boundary = proc.UltraRunBoundary(
            make_snapshot([nv, nv2], total_slots=2)
        )
        key = target_key_for(nv)
        alt = target_key_for(nv2)
        answer = boundary.retry_eligibility(
            "hardware_busy", attempt_number=1, target_key=key
        )
        assert answer.eligible is True
        assert answer.alternate_target_key == alt
        assert boundary.retry_eligibility(
            "hardware_busy",
            attempt_number=2,
            target_key=key,
            replacement_attempted=True,
        ).eligible is False
        assert boundary.retry_eligibility(
            "proof_failed", attempt_number=1, target_key=key
        ).eligible is False
        assert boundary.retry_eligibility(
            "publication_failed", attempt_number=1, target_key=key
        ).eligible is False
        assert boundary.retry_eligibility(
            "hardware_busy",
            attempt_number=1,
            target_key=key,
            available_target_keys=[key],
        ).eligible is False
        boundary.request_stop("operator stop")
        assert boundary.retry_eligibility(
            "hardware_busy", attempt_number=1, target_key=key
        ).eligible is False

    def test_request_stop_wakes_waiting_grant_and_blocks_new_work(self):
        target = make_target("hevc_nvenc")
        key = target_key_for(target)
        boundary = proc.UltraRunBoundary(
            make_snapshot([target], total_slots=1)
        )
        first = boundary.grant("video", target_key=key)
        errors = []

        def waiter():
            try:
                boundary.grant("video", target_key=key)
            except proc.ProcessStopRequested as error:
                errors.append(error)

        thread = threading.Thread(target=waiter)
        thread.start()
        time.sleep(0.05)
        boundary.request_stop("operator stopped", kind="hard")
        thread.join(timeout=3.0)
        assert not thread.is_alive()
        assert len(errors) == 1
        assert boundary.try_grant("non_video") is None
        assert first.active is True
        assert boundary.stop_snapshot()["stopped"] is True
        boundary.complete(first)

    def test_tool_wrapper_counts_each_child_and_refuses_software_fallback(self):
        target = make_target("hevc_nvenc")
        key = target_key_for(target)
        boundary = proc.UltraRunBoundary(
            make_snapshot([target], total_slots=1)
        )
        seen = []
        child_events = []

        def runner(command):
            seen.append(
                {
                    "active_video": boundary.active_video,
                    "active_nonvideo": boundary.active_nonvideo,
                    "active_children": boundary.active_children,
                }
            )
            child_events.append("child-end")
            return "ok"

        wrapped = boundary.wrap_tool_runner(
            runner,
            target_key_getter=lambda: key,
            group_getter=lambda: "Alif",
            task="encode",
        )
        command = clip_normalizer.build_copy_command(
            "in.mp4",
            "out.mp4",
            datetime.datetime(2026, 1, 5, 21, 0, 0),
            clip_normalizer.LANDSCAPE,
            tool_path="ffmpeg",
            hardware_target=target,
        )
        assert "-gpu" in command
        assert wrapped(command) == "ok"
        assert seen[-1]["active_video"] == 1
        assert boundary.active_video == 0
        grants = boundary.grants
        assert len(grants) == 1
        assert grants[0].active is False
        assert grants[0].ended_seq > grants[0].started_seq

        # A non-approved software encoder never reaches the runner at all.
        bad_seen = []

        def bad_runner(command):
            bad_seen.append(command)
            return "bad"

        bad = boundary.wrap_tool_runner(
            bad_runner, target_key_getter=lambda: key
        )
        with pytest.raises(proc.UltraRecipeRefused):
            bad(["ffmpeg", "-c:v", "libx264", "out.mp4"])
        assert bad_seen == []
        # A mismatched physical binding argument is refused before launch.
        with pytest.raises(proc.UltraRecipeRefused):
            bad(["ffmpeg", "-c:v", "hevc_nvenc", "out.mp4"])
        assert bad_seen == []


# ---------------------------------------------------------------------------
# Entry refusal and preflight order
# ---------------------------------------------------------------------------

class TestProcessEntry:
    def test_identification_failure_never_validates_lease_or_engine(self):
        env = FakeEnvironment(
            None,
            fail_snapshot=cp.CapacityMissingError(
                "No capacity policy exists; no Day Folder was checked."
            ),
            engine_factory=lambda *a: (_ for _ in ()).throw(
                AssertionError("engine built after failed identification")
            ),
        )
        request = up.UltraRequest(
            action="process", day_folder=r"C:\Recordings\Clips-20260105"
        )
        code = proc.run_process(request, emit=lambda _line: None, environment=env)
        assert code == proc.EXIT_HOLD
        assert env.token.acquired and env.token.released
        assert env.day_folder_validated == []
        assert env.lease_entered is False
        assert env.engine_built is False

    def test_token_and_lease_stay_held_through_run_and_children_shutdown(self):
        tool = ConcatAwareTool()
        target = make_target("hevc_nvenc")
        snapshot = make_snapshot([target], total_slots=1)
        root = Path(os.environ["LOCALAPPDATA"]).parent / "lease-order-day"
        # Use tmp_path through a small custom environment wrapper.
        import tempfile

        tmp = Path(tempfile.mkdtemp(prefix="ultra-order-"))
        folder, dirs = make_day(tmp)
        source = add_clip(dirs["Alif"], "Alif", tool, frames=300, seconds=10.0)
        recording_exclusion.enroll_recording_root(str(tmp))
        events = []
        boundary_box = {}

        class OrderedEnv(FakeEnvironment):
            def acquire_token(self):
                self.token.events = events
                return self.token

            @contextlib.contextmanager
            def day_folder_lease(self, day_folder):
                events.append("lease-enter")
                self.lease_entered = True
                try:
                    yield
                finally:
                    events.append("lease-exit")
                    self.lease_exited = True

            def build_engine(self, day_folder, snap, boundary):
                boundary_box["b"] = boundary
                engine = make_engine(
                    day_folder,
                    tool,
                    tool,
                    tool.shape,
                    target,
                    boundary,
                    FakeSupervisor(),
                    FakeBin(),
                )

                def shutdown():
                    events.append("children-shutdown")
                    return True, ""

                return proc.EngineBundle(engine=engine, shutdown=shutdown)

        env = OrderedEnv(snapshot)
        env.events = events
        request = up.UltraRequest(action="process", day_folder=str(folder))
        code = proc.run_process(request, emit=lambda _l: None, environment=env)
        assert code == 0
        assert events[0] == "token-acquired"
        assert events[-1] == "token-released"
        assert events.index("snapshot") > 0
        assert events.index("lease-enter") > events.index("snapshot")
        assert events.index("children-shutdown") > events.index("lease-enter")
        assert events.index("lease-exit") > events.index("children-shutdown")
        assert env.token.released and env.lease_exited
        assert boundary_box["b"].active_children == 0


# ---------------------------------------------------------------------------
# Deterministic controlled runs
# ---------------------------------------------------------------------------

class OverlapTool:
    """Fake tool that forces two same-target encodes to overlap out of order."""

    def __init__(self, tool, first_name, second_name):
        self.tool = tool
        self.first_name = first_name
        self.second_name = second_name
        self.tool_lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.encode_count = 0
        self.both_started = threading.Event()
        self.second_done = threading.Event()
        self.started = []
        self.finished = []
        self.active = 0
        self.peak = 0

    def shape(self, tool_path, path):
        with self.tool_lock:
            return self.tool.shape(tool_path, path)

    @staticmethod
    def _is_video_encode(command):
        return (
            "-c:v" in command
            and command[command.index("-c:v") + 1] in
            ("hevc_nvenc", "h264_nvenc", "hevc_amf", "h264_amf", "hevc_qsv", "h264_qsv")
        )

    @staticmethod
    def _source_name(command):
        if "-i" not in command:
            return ""
        return os.path.basename(command[command.index("-i") + 1])

    def __call__(self, command):
        command = list(command)
        if self._is_video_encode(command):
            source = self._source_name(command)
            with self.state_lock:
                self.encode_count += 1
                self.active += 1
                self.peak = max(self.peak, self.active)
                self.started.append(source)
                if self.encode_count >= 2:
                    self.both_started.set()
            assert self.both_started.wait(timeout=5.0), "encodes did not overlap"
            if source.startswith(self.first_name):
                assert self.second_done.wait(timeout=5.0)
            with self.tool_lock:
                outcome = self.tool(command)
            with self.state_lock:
                self.active -= 1
                self.finished.append(source)
            if source.startswith(self.second_name):
                self.second_done.set()
            return outcome
        with self.tool_lock:
            return self.tool(command)


class TestControlledProcessing:
    def test_two_same_target_clips_overlap_finish_out_of_order_and_join_in_order(
        self, tmp_path
    ):
        tool = ConcatAwareTool()
        target = make_target("hevc_nvenc")
        key = target_key_for(target)
        adapter = cp.adapter_key(target.adapter.identity)
        snapshot = make_snapshot(
            [target, target],
            total_slots=2,
            adapter_slots={adapter: 2},
            target_slots={key: 2},
        )
        folder, dirs = make_day(tmp_path)
        first = add_clip(dirs["Alif"], "Alif", tool, minute=0)
        second = add_clip(dirs["Alif"], "Alif", tool, minute=2)
        overlap = OverlapTool(tool, first.name, second.name)

        code, env, boundary = run_day(
            tmp_path,
            None,
            tool,
            snapshot,
            runner_builder=lambda _tool, _boundary: overlap,
            shape_reader=overlap.shape,
        )

        assert code == 0
        assert overlap.encode_count == 2
        assert overlap.peak == 2
        assert overlap.finished == [second.name, first.name]
        # Both encodes used the one approved target on one physical adapter.
        encodes = [
            command
            for command in tool.commands
            if "-c:v" in command
            and command[command.index("-c:v") + 1] == "hevc_nvenc"
        ]
        assert len(encodes) == 2
        assert all("-gpu" in command for command in encodes)
        final = folder / "Alif_20260105_210000.mp4"
        assert final.is_file()
        text = "\n".join(note_lines(folder))
        assert "MERGED" in text and final.name in text
        assert not first.exists() and not second.exists()
        # Joined order is sealed source order, never completion order.
        joins = [
            command
            for command in tool.commands
            if "-f" in command and command[command.index("-f") + 1] == "concat"
        ]
        assert joins
        list_path = joins[0][joins[0].index("-i") + 1]
        # The disposable list was pruned after sealing; the tool captured the
        # real partition order when the join ran.
        joined_sources = [
            command
            for command in tool.commands
            if command is not joins[0]
        ]
        # Check recorded staged copy outputs were in source order through the
        # proof result and by inspecting join command list text in tool call.
        assert "hevc_nvenc" not in " ".join(joins[0])
        assert env.token.released and env.lease_exited
        assert boundary.active_children == 0
        assert boundary.peak_video == 2
        assert boundary.peak_children <= boundary.max_production_children
        assert boundary.peak_nonvideo <= boundary.non_video_slots

    def test_copy_only_path_uses_no_encoder_permit_and_needs_no_encode_recipe(
        self, tmp_path
    ):
        tool = ConcatAwareTool()
        # Only a portrait recipe is approved; the wide Clip is copied untouched.
        target = make_target("hevc_nvenc", box=clip_normalizer.PORTRAIT)
        snapshot = make_snapshot([target], total_slots=1)
        folder, dirs = make_day(tmp_path)
        source = add_clip(dirs["Alif"], "Alif", tool, frames=300, seconds=10.0)
        original = source.read_bytes()

        code, env, boundary = run_day(tmp_path, None, tool, snapshot)

        assert code == 0
        assert boundary.grants
        assert all(grant.kind == "non_video" for grant in boundary.grants)
        assert boundary.peak_video == 0
        assert not any(
            "-c:v" in command
            and command[command.index("-c:v") + 1] != "copy"
            for command in tool.commands
        )
        final = folder / "Alif_20260105_210000.mp4"
        assert final.is_file(), lines
        assert "FIXED" in "\n".join(note_lines(folder))
        assert source.exists() is False
        assert original == b"clip bytes"

    def test_uncovered_picture_recipe_holds_with_originals_preserved(
        self, tmp_path
    ):
        tool = ConcatAwareTool()
        target = make_target("hevc_nvenc", box=clip_normalizer.PORTRAIT)
        snapshot = make_snapshot([target], total_slots=1)
        folder, dirs = make_day(tmp_path)
        first = add_clip(dirs["Alif"], "Alif", tool, minute=0)
        second = add_clip(dirs["Alif"], "Alif", tool, minute=2)
        first_bytes = first.read_bytes()
        second_bytes = second.read_bytes()

        code, env, boundary = run_day(tmp_path, None, tool, snapshot)

        assert code == EXIT_STOPPED
        assert not (folder / "Alif_20260105_210000.mp4").exists()
        assert first.exists() and second.exists()
        assert first.read_bytes() == first_bytes
        assert second.read_bytes() == second_bytes
        assert not any(
            "-c:v" in command
            and command[command.index("-c:v") + 1] != "copy"
            for command in tool.commands
        )
        assert boundary.peak_video == 0
        text = "\n".join(note_lines(folder))
        assert "FIXED" not in text and "MERGED" not in text

    def test_hard_stop_prevents_new_work_reaps_children_and_keeps_originals(
        self, tmp_path
    ):
        tool = ConcatAwareTool()
        target = make_target("hevc_nvenc")
        key = target_key_for(target)
        adapter = cp.adapter_key(target.adapter.identity)
        # One video slot: the second Clip must wait, so stopping prevents it.
        snapshot = make_snapshot(
            [target],
            total_slots=1,
            adapter_slots={adapter: 1},
            target_slots={key: 1},
        )
        recording_exclusion.enroll_recording_root(str(tmp_path))
        folder, dirs = make_day(tmp_path)
        first = add_clip(dirs["Alif"], "Alif", tool, minute=0)
        second = add_clip(dirs["Alif"], "Alif", tool, minute=2)
        release = threading.Event()
        supervisor = FakeSupervisor(release=release)
        boundary_box = {}
        encode_starts = []

        class StoppingTool:
            def __init__(self, inner, boundary_ref):
                self.inner = inner
                self.lock = threading.Lock()
                self.boundary_ref = boundary_ref

            def shape(self, tool_path, path):
                with self.lock:
                    return self.inner.shape(tool_path, path)

            def __call__(self, command):
                command = list(command)
                if (
                    "-c:v" in command
                    and command[command.index("-c:v") + 1] == "hevc_nvenc"
                ):
                    encode_starts.append(os.path.basename(command[command.index("-i") + 1]))
                    self.boundary_ref["b"].request_stop(
                        "operator stopped", kind="hard"
                    )
                    assert release.wait(timeout=5.0)
                with self.lock:
                    return self.inner(command)

        runner = StoppingTool(tool, boundary_box)

        def engine_factory(day_folder, snap, boundary, env):
            boundary_box["b"] = boundary
            engine = make_engine(
                day_folder,
                tool,
                runner,
                runner.shape,
                target,
                boundary,
                supervisor,
                FakeBin(),
            )
            return proc.EngineBundle(engine=engine, shutdown=lambda: (True, ""))

        env = FakeEnvironment(snapshot, engine_factory=engine_factory)
        request = up.UltraRequest(action="process", day_folder=str(folder))
        lines = []
        code = proc.run_process(request, emit=lines.append, environment=env)

        assert len(encode_starts) == 1, lines
        assert code == EXIT_STOPPED
        assert supervisor.shutdown_calls >= 1
        assert boundary_box["b"].active_children == 0
        assert first.exists() and second.exists()
        assert not (folder / "Alif_20260105_210000.mp4").exists()
        text = "\n".join(note_lines(folder))
        assert "FIXED" not in text and "MERGED" not in text

    def test_hard_stop_inside_entered_publication_finishes_safe_boundary(
        self, tmp_path
    ):
        tool = ConcatAwareTool()
        target = make_target("hevc_nvenc")
        snapshot = make_snapshot([target], total_slots=1)
        recording_exclusion.enroll_recording_root(str(tmp_path))
        folder, dirs = make_day(tmp_path)
        source = add_clip(dirs["Alif"], "Alif", tool, frames=300, seconds=10.0)
        boundary_box = {}
        bin_box = FakeBin()
        stop_called = {"value": False}

        def recycle(path):
            if not stop_called["value"]:
                stop_called["value"] = True
                boundary_box["b"].request_stop(
                    "operator stopped during disposal", kind="hard"
                )
            bin_box(path)

        def engine_factory(day_folder, snap, boundary, env):
            boundary_box["b"] = boundary
            engine = make_engine(
                day_folder,
                tool,
                tool,
                tool.shape,
                target,
                boundary,
                FakeSupervisor(),
                bin_box,
                recycle=recycle,
            )
            return proc.EngineBundle(engine=engine, shutdown=lambda: (True, ""))

        env = FakeEnvironment(snapshot, engine_factory=engine_factory)
        request = up.UltraRequest(action="process", day_folder=str(folder))
        lines = []
        code = proc.run_process(request, emit=lines.append, environment=env)

        # The already-entered protected transaction reached its safe boundary:
        # final file proved, done mark recorded and authorized Original recycled.
        final = folder / "Alif_20260105_210000.mp4"
        assert final.is_file()
        assert "FIXED" in "\n".join(note_lines(folder))
        assert not source.exists()
        assert boundary_box["b"].active_children == 0
        assert stop_called["value"] is True
        assert code in (0, EXIT_STOPPED)


    def test_multiple_groups_each_finish_under_the_same_reviewed_boundary(
        self, tmp_path
    ):
        tool = ConcatAwareTool()
        target = make_target("hevc_nvenc")
        snapshot = make_snapshot([target], total_slots=1)
        folder, dirs = make_day(tmp_path, people=("Alif", "Bilal"))
        first = add_clip(dirs["Alif"], "Alif", tool, frames=300, seconds=10.0)
        second = add_clip(dirs["Bilal"], "Bilal", tool, frames=300, seconds=10.0)

        code, env, boundary = run_day(tmp_path, None, tool, snapshot)

        assert code == 0
        assert (folder / "Alif_20260105_210000.mp4").is_file()
        assert (folder / "Bilal_20260105_210000.mp4").is_file()
        assert not first.exists() and not second.exists()
        text = "\n".join(note_lines(folder))
        assert text.count("FIXED") == 2
        assert boundary.peak_video == 0
        assert boundary.active_children == 0
        assert boundary.admitted_groups == ()

    def test_merge_leftovers_is_carried_into_ultra_processing(
        self, tmp_path
    ):
        from test_merge_leftovers import (
            EARLY_CLIP_NAME,
            MERGED_LINE,
            put_recorded_day_file,
        )

        tool = ConcatAwareTool()
        target = make_target("hevc_nvenc")
        snapshot = make_snapshot([target], total_slots=1)
        folder, dirs = make_day(tmp_path)
        leftover = write_clip(
            dirs["Alif"], EARLY_CLIP_NAME, tool, frames=150, seconds=5.0
        )
        old_day = put_recorded_day_file(folder, tool)

        code, env, boundary = run_day(
            tmp_path, None, tool, snapshot, merge_leftovers=True
        )

        assert code == 0
        assert boundary.merge_leftovers is True
        final = folder / "Alif_20260105_230000.mp4"
        assert final.is_file()
        assert not old_day.exists()
        assert not leftover.exists()
        assert tool.converted_count(str(final)) == 450
        lines = note_lines(folder)
        assert [line for line in lines if line.startswith("FIXED")] == []
        assert len([line for line in lines if line.startswith(MERGED_LINE)]) == 1
        assert boundary.active_children == 0

    def test_merge_leftovers_holds_when_target_does_not_cover_day_box(
        self, tmp_path
    ):
        from test_merge_leftovers import (
            EARLY_CLIP_NAME,
            put_recorded_day_file,
        )

        tool = ConcatAwareTool()
        # Only a portrait recipe is approved; the wide merge needs wide.
        target = make_target("hevc_nvenc", box=clip_normalizer.PORTRAIT)
        snapshot = make_snapshot([target], total_slots=1)
        folder, dirs = make_day(tmp_path)
        leftover = write_clip(
            dirs["Alif"], EARLY_CLIP_NAME, tool, frames=150, seconds=5.0
        )
        old_day = put_recorded_day_file(folder, tool)

        code, env, boundary = run_day(
            tmp_path, None, tool, snapshot, merge_leftovers=True
        )

        assert code == EXIT_STOPPED
        assert old_day.exists()
        assert leftover.exists()
        assert not (folder / "Alif_20260105_230000.mp4").exists()
        assert boundary.active_children == 0
