"""Reproducible live Windows writer-safety evidence for ticket 19-09.

Run with the project's Windows Python:

    .\\.venv\\Scripts\\python.exe tools\\verify_19_writer_safety.py \\
        --json docs\\verification\\19-live-windows-writer-safety.json

The script uses only disposable roots and generated media.  It never touches a
production recording root.  Most cases run the real shipped recorder against
a real FFmpeg child reading a generated HLS fixture from a throttled local
HTTP server; deterministic cleanup cases live in
``tests/test_ticket_09_writer_safety.py`` and the related existing suites.

Windows share 'user' exposes C:\\Users\\user on this machine, so enrollment
correctly refuses a root inside the usual user temp folder.  Live enrolled
roots therefore use a short-lived disposable folder under ProgramData (or
``--root-base``), which is removed at the end unless ``--keep`` is given.
Generated media, the control store and scratch stay in the temp folder.
"""

from __future__ import annotations

import argparse
import ctypes
import datetime
import functools
import http.server
import json
import logging
import os
import platform
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import recording_exclusion, recorder  # noqa: E402

DAY = datetime.date(2026, 1, 5)
MOMENT = datetime.datetime(2026, 1, 5, 23, 15)
DAY_FOLDER_NAME = "Clips-20260105"
TEMP_ROOT = Path(
    os.environ.get("TEMP", r"C:\Users\user\AppData\Local\Temp")
) / "opencode"


class SlowHlsHandler(http.server.SimpleHTTPRequestHandler):
    delay = 1.0
    requests = None

    def log_message(self, _format, *args):
        return

    def do_GET(self):
        requests = getattr(self.server, "requests", None)
        if requests is not None:
            requests.append(
                {"path": self.path, "at": round(time.time(), 3)}
            )
        if self.path.lower().endswith(".ts"):
            time.sleep(getattr(self.server, "delay", 1.0))
        super().do_GET()


class QuietHttpsServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # A killed FFmpeg child closes its HTTP request abruptly; that is
        # expected in these cases and must not print a traceback.
        return


class SlowHlsServer:
    def __init__(self, directory: str, delay: float = 1.0):
        self.directory = directory
        self.delay = delay
        self.requests = []
        self.server = None
        self.thread = None
        self.url = ""

    def __enter__(self):
        handler = functools.partial(SlowHlsHandler, directory=self.directory)
        self.server = QuietHttpsServer(
            ("127.0.0.1", 0), handler
        )
        self.server.delay = self.delay
        self.server.requests = self.requests
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/index.m3u8"
        return self

    def __exit__(self, *_exc):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        return False


def _process_alive(pid: int) -> bool:
    if not pid:
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    process_query_limited_information = 0x1000
    still_active = 259
    handle = kernel32.OpenProcess(
        process_query_limited_information, False, int(pid)
    )
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return int(code.value) == still_active
    finally:
        kernel32.CloseHandle(handle)


def _terminate_pid(pid: int) -> None:
    subprocess.run(
        ["taskkill", "/F", "/PID", str(int(pid))],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )


def _wait_until(predicate, timeout: float, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _write_marker(path: str, payload: dict) -> None:
    target = Path(path)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(temporary, target)


def _read_marker(path: str, timeout: float = 20.0, process=None) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if os.path.isfile(path):
            try:
                data = json.loads(Path(path).read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except (OSError, ValueError):
                pass
        if process is not None and process.poll() is not None:
            error = ""
            try:
                error = (process.stderr.read() or "").strip()
            except Exception:
                pass
            raise RuntimeError(
                f"launcher exited ({process.returncode}) before marker: {error}"
            )
        time.sleep(0.05)
    raise RuntimeError(f"launcher marker was not written: {path}")


def _probe_finish(day_folder: str, group: str = "Alice") -> dict:
    try:
        scope = recording_exclusion.acquire_finish_scope(
            day_folder, group, []
        )
    except recording_exclusion.RecordingExclusionBusy as error:
        return {"result": "busy", "error": str(error)}
    except recording_exclusion.RecordingExclusionUnavailable as error:
        return {"result": "unavailable", "error": str(error)}
    else:
        scope.release()
        return {"result": "acquired"}


def _probe_writer(root: str, group: str = "Alice") -> dict:
    try:
        admission = recording_exclusion.acquire_writer_scope(
            root, "Clips", DAY, group, create_day_folder=False
        )
    except recording_exclusion.RecordingExclusionBusy as error:
        return {"result": "busy", "error": str(error)}
    except recording_exclusion.RecordingExclusionUnavailable as error:
        return {"result": "unavailable", "error": str(error)}
    else:
        admission.release()
        return {"result": "acquired"}


def _probe_screen_namespace(day_folder: str) -> dict:
    try:
        scope = recording_exclusion.acquire_day_scope(
            day_folder, screen_namespace=True
        )
    except recording_exclusion.RecordingExclusionBusy as error:
        return {"result": "busy", "error": str(error)}
    except recording_exclusion.RecordingExclusionUnavailable as error:
        return {"result": "unavailable", "error": str(error)}
    else:
        scope.release()
        return {"result": "acquired"}


def _wait_clips(folder: str, minimum: int, timeout: float = 15.0) -> list:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if os.path.isdir(folder):
            names = sorted(
                name
                for name in os.listdir(folder)
                if name.lower().endswith(".mp4")
            )
            if len(names) >= minimum:
                return names
        time.sleep(0.05)
    if os.path.isdir(folder):
        return sorted(
            name for name in os.listdir(folder) if name.lower().endswith(".mp4")
        )
    return []


def _recorder_settings(
    root: str,
    stream_url: str,
    ffmpeg: str,
    *,
    person_name: str = "Alice",
    username: str = "Alice",
    clip_name_prefix: str = "Alice_",
    reconnect_seconds: float = 0.0,
) -> recorder.RecorderSettings:
    return recorder.RecorderSettings(
        stream_url=stream_url,
        output_dir=root,
        clip_seconds=1,
        reconnect_seconds=reconnect_seconds,
        ffmpeg_path=ffmpeg,
        folder_prefix="Clips",
        person_name=person_name,
        clip_name_prefix=clip_name_prefix,
        recording_day_rule=lambda _moment: DAY,
        stream_username=username,
        retry_limit=2,
    )


def _launcher_main(args) -> int:
    """Child process mode used for parent-death and process-kill cases."""
    os.environ[recording_exclusion.CONTROL_STORE_ENV] = args.store
    marker = args.marker
    if args.launcher_mode == "hold":
        admission = recording_exclusion.acquire_writer_scope(
            args.root, "Clips", DAY, "Alice"
        )
        _write_marker(
            marker,
            {
                "pid": os.getpid(),
                "stage": "writer_scope_held",
                "day_folder": admission.day_folder,
            },
        )
        time.sleep(120)
        admission.release()
        return 0
    settings = _recorder_settings(
        args.root,
        args.url,
        args.ffmpeg,
        reconnect_seconds=0.0,
    )
    engine = recorder.Recorder(settings)
    if args.launcher_mode == "prejob":
        def pause_before_job(child):
            _write_marker(
                marker,
                {
                    "pid": child.pid,
                    "stage": "before_job_assignment",
                    "launcher_pid": os.getpid(),
                },
            )
            time.sleep(120)

        recorder._children_job.place = pause_before_job
        engine.start(MOMENT)
        return 0
    if args.launcher_mode == "job":
        started = engine.start(MOMENT)
        _write_marker(
            marker,
            {
                "pid": engine._child.pid if engine._child else 0,
                "stage": "after_job_assignment",
                "launcher_pid": os.getpid(),
                "started": bool(started),
            },
        )
        time.sleep(120)
        return 0
    raise SystemExit(f"unknown launcher mode: {args.launcher_mode}")


def _start_launcher(
    mode: str,
    root: str,
    store: str,
    marker: str,
    url: str,
    ffmpeg: str,
    extra=None,
) -> subprocess.Popen:
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--launcher-mode",
        mode,
        "--root",
        root,
        "--store",
        store,
        "--marker",
        marker,
        "--url",
        url,
        "--ffmpeg",
        ffmpeg,
    ]
    return subprocess.Popen(
        command + list(extra or []),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _case_handle_inheritance(
    base: Path, ffmpeg: str, url: str, store: str, delay: float
) -> dict:
    root = str(base / "root-inherit")
    os.makedirs(root)
    recording_exclusion.enroll_recording_root(root)
    day_folder = os.path.join(root, DAY_FOLDER_NAME)
    person_folder = os.path.join(day_folder, "Alice")
    engine = recorder.Recorder(_recorder_settings(root, url, ffmpeg))
    events = []
    probes = []
    segments = []
    try:
        started = engine.start(MOMENT)
        events.append({"event": "start", "returned": bool(started)})
        if not started:
            return {"status": "failed", "events": events}
        child = engine._child
        child_pid = child.pid if child is not None else 0
        events.append({"event": "child_pid", "pid": child_pid})
        first = _wait_clips(person_folder, 1, timeout=15)
        for name in first:
            segments.append(
                {
                    "name": name,
                    "observed_at": round(time.time(), 3),
                    "child_alive": _process_alive(child_pid),
                }
            )
        probes.append(
            {
                "when": "after_first_segment_while_launcher_holds",
                "probe": _probe_finish(day_folder, "Alice"),
                "unrelated_group": _probe_writer(root, "Bob"),
            }
        )
        # Close the launcher's own copies while the real FFmpeg child keeps
        # running; the child must retain the inherited handles.
        admission = engine._exclusion_admission
        engine._exclusion_admission = None
        admission.release()
        events.append({"event": "launcher_handle_copies_released"})
        probes.append(
            {
                "when": "after_launcher_release_before_next_segments",
                "probe": _probe_finish(day_folder, "Alice"),
            }
        )
        latest = list(first)
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline and len(latest) < 2:
            latest = _wait_clips(person_folder, len(latest) + 1, timeout=2)
        for name in latest:
            if name not in [item["name"] for item in segments]:
                segments.append(
                    {
                        "name": name,
                        "observed_at": round(time.time(), 3),
                        "child_alive": _process_alive(child_pid),
                    }
                )
        probes.append(
            {
                "when": "after_next_segment_open_launcher_released",
                "files": latest,
                "probe": _probe_finish(day_folder, "Alice"),
            }
        )
        # Let FFmpeg stop through the recorder and observe actual exit.
        stopped = engine.stop()
        child_exited = not _process_alive(child_pid)
        events.append(
            {
                "event": "stop",
                "returned": bool(stopped),
                "child_exited": child_exited,
            }
        )
        probes.append(
            {
                "when": "after_child_exit",
                "probe": _probe_finish(day_folder, "Alice"),
            }
        )
        passed = (
            started
            and probes[0]["probe"]["result"] == "busy"
            and probes[0]["unrelated_group"]["result"] == "acquired"
            and probes[1]["probe"]["result"] == "busy"
            and len(segments) >= 2
            and probes[2]["probe"]["result"] == "busy"
            and child_exited
            and probes[3]["probe"]["result"] == "acquired"
        )
        return {
            "status": "passed" if passed else "failed",
            "events": events,
            "segments": segments,
            "probes": probes,
            "retained_files": latest,
            "safe_disposal": "disposable root removed after run",
        }
    finally:
        try:
            engine.stop()
        except Exception:
            pass


def _case_reconnect(
    base: Path, ffmpeg: str, url: str, store: str
) -> dict:
    root = str(base / "root-reconnect")
    os.makedirs(root)
    recording_exclusion.enroll_recording_root(root)
    day_folder = os.path.join(root, DAY_FOLDER_NAME)
    engine = recorder.Recorder(
        _recorder_settings(root, url, ffmpeg, reconnect_seconds=0.0)
    )
    events = []
    probes = []
    try:
        started = engine.start(MOMENT)
        if not started or engine._child is None:
            return {"status": "failed", "events": [{"start": bool(started)}]}
        first_child = engine._child
        first_pid = first_child.pid
        events.append({"event": "first_child", "pid": first_pid})
        first_child.kill()
        first_child.wait(timeout=10)
        events.append(
            {
                "event": "first_child_exited",
                "exit_code": first_child.poll(),
                "process_alive": _process_alive(first_pid),
            }
        )
        probes.append(
            {
                "when": "after_actual_child_exit_before_supervise",
                "probe": _probe_finish(day_folder, "Alice"),
            }
        )
        engine.supervise(MOMENT + datetime.timedelta(seconds=1))
        probes.append(
            {
                "when": "after_supervise_noticed_exit",
                "status": engine.status(),
                "probe": _probe_finish(day_folder, "Alice"),
            }
        )
        engine.supervise(MOMENT + datetime.timedelta(seconds=2))
        reconnected = engine.is_running()
        second_pid = engine._child.pid if engine._child is not None else 0
        events.append(
            {
                "event": "reconnect",
                "running": bool(reconnected),
                "new_pid": second_pid,
                "new_pid_differs": second_pid != first_pid,
            }
        )
        probes.append(
            {
                "when": "after_reconnect_new_child",
                "probe": _probe_finish(day_folder, "Alice"),
            }
        )
        stopped = engine.stop()
        second_exited = not _process_alive(second_pid)
        events.append(
            {
                "event": "stop_reconnected",
                "returned": bool(stopped),
                "second_child_exited": second_exited,
            }
        )
        probes.append(
            {
                "when": "after_second_child_exit",
                "probe": _probe_finish(day_folder, "Alice"),
            }
        )
        passed = (
            probes[0]["probe"]["result"] == "busy"
            and probes[1]["probe"]["result"] == "acquired"
            and reconnected
            and second_pid != first_pid
            and probes[2]["probe"]["result"] == "busy"
            and second_exited
            and probes[3]["probe"]["result"] == "acquired"
        )
        return {
            "status": "passed" if passed else "failed",
            "events": events,
            "probes": probes,
            "retained_files": _wait_clips(
                os.path.join(day_folder, "Alice"), 0, timeout=0
            ),
            "safe_disposal": "disposable root removed after run",
        }
    finally:
        try:
            engine.stop()
        except Exception:
            pass


def _case_parent_death(
    base: Path,
    ffmpeg: str,
    url: str,
    store: str,
    mode: str,
    *,
    root: str,
    day_folder: str,
) -> dict:
    marker = str(base / f"marker-{mode}.json")
    launcher = _start_launcher(mode, root, store, marker, url, ffmpeg)
    events = []
    probes = []
    child_pid = 0
    try:
        data = _read_marker(marker, process=launcher)
        child_pid = int(data.get("pid") or 0)
        events.append(
            {
                "event": "launcher_ready",
                "mode": mode,
                "launcher_pid": launcher.pid,
                "child_pid": child_pid,
                "stage": data.get("stage"),
            }
        )
        probes.append(
            {
                "when": "while_launcher_alive",
                "probe": _probe_finish(day_folder, "Alice"),
            }
        )
        launcher.kill()
        launcher.wait(timeout=10)
        events.append(
            {
                "event": "launcher_hard_killed",
                "exit_code": launcher.returncode,
                "launcher_alive": _process_alive(launcher.pid),
            }
        )
        time.sleep(0.3)
        child_alive_after_parent = _process_alive(child_pid)
        probe_after_parent = _probe_finish(day_folder, "Alice")
        probes.append(
            {
                "when": "after_launcher_hard_killed",
                "child_alive": child_alive_after_parent,
                "probe": probe_after_parent,
            }
        )
        if mode == "prejob":
            # Before job assignment the child must survive the parent's death
            # and keep the inherited holds until its own actual exit.
            survived = child_alive_after_parent
            held = probe_after_parent["result"] == "busy"
            if child_alive_after_parent:
                _terminate_pid(child_pid)
                _wait_until(lambda: not _process_alive(child_pid), timeout=10)
            events.append(
                {
                    "event": "child_ended",
                    "was_alive_after_parent_death": survived,
                    "alive_after_terminate": _process_alive(child_pid),
                }
            )
            probe_after_child = _probe_finish(day_folder, "Alice")
            probes.append(
                {
                    "when": "after_surviving_child_exit",
                    "child_exit_observed": not _process_alive(child_pid),
                    "probe": probe_after_child,
                }
            )
            passed = (
                probes[0]["probe"]["result"] == "busy"
                and survived
                and held
                and not _process_alive(child_pid)
                and probe_after_child["result"] == "acquired"
            )
        else:
            # After job assignment, closing the parent's job handle ends the
            # child; hold is released only once the child is actually gone.
            killed = _wait_until(
                lambda: not _process_alive(child_pid), timeout=10
            )
            probe_after_job = _probe_finish(day_folder, "Alice")
            probes.append(
                {
                    "when": "after_job_closed_by_parent_death",
                    "child_exit_observed": killed,
                    "probe": probe_after_job,
                }
            )
            if not killed and _process_alive(child_pid):
                _terminate_pid(child_pid)
            passed = (
                probes[0]["probe"]["result"] == "busy"
                and killed
                and probe_after_job["result"] == "acquired"
            )
        return {
            "status": "passed" if passed else "failed",
            "events": events,
            "probes": probes,
            "retained_files": _wait_clips(
                os.path.join(day_folder, "Alice"), 0, timeout=0
            ),
            "safe_disposal": "disposable root removed after run",
        }
    finally:
        if launcher.poll() is None:
            launcher.kill()
            launcher.wait(timeout=10)
        if child_pid and _process_alive(child_pid):
            _terminate_pid(child_pid)


def _case_reboot_boundary(base: Path, store: str) -> dict:
    root = str(base / "root-reboot")
    os.makedirs(root)
    day_folder = os.path.join(root, DAY_FOLDER_NAME)
    os.makedirs(day_folder)
    recording_exclusion.enroll_recording_root(root)
    marker = str(base / "marker-hold.json")
    launcher = _start_launcher(
        "hold", root, store, marker, "", ""
    )
    events = []
    probes = []
    try:
        data = _read_marker(marker, process=launcher)
        events.append({"event": "holder_ready", "pid": data.get("pid")})
        probe_while = _probe_finish(day_folder, "Alice")
        probes.append({"when": "while_holder_alive", "probe": probe_while})
        launcher.kill()
        launcher.wait(timeout=10)
        events.append(
            {
                "event": "holder_hard_killed",
                "exit_code": launcher.returncode,
                "holder_alive": _process_alive(launcher.pid),
            }
        )
        time.sleep(0.2)
        probe_after = _probe_finish(day_folder, "Alice")
        probes.append(
            {"when": "after_hard_exit_kernel_release", "probe": probe_after}
        )
        store_files = sorted(
            name
            for name in os.listdir(
                os.environ[recording_exclusion.CONTROL_STORE_ENV]
            )
            if name.endswith(".lock")
        )
        passed = (
            probe_while["result"] == "busy"
            and probe_after["result"] == "acquired"
        )
        return {
            "status": "passed" if passed else "failed",
            "events": events,
            "probes": probes,
            "control_store_lock_files_present": len(store_files),
            "actual_os_reboot": False,
            "note": (
                "Simulated reboot boundary: hard process death closes kernel "
                "handles; stationary lock entries remain but no longer hold. "
                "A real OS reboot was not performed."
            ),
            "safe_disposal": "disposable root removed after run",
        }
    finally:
        if launcher.poll() is None:
            launcher.kill()
            launcher.wait(timeout=10)


def _case_screen_recording(
    base: Path, ffmpeg: str, url: str, store: str
) -> dict:
    root = str(base / "root-screen")
    os.makedirs(root)
    recording_exclusion.enroll_recording_root(root)
    day_folder = os.path.join(root, DAY_FOLDER_NAME)
    settings = _recorder_settings(
        root,
        url,
        ffmpeg,
        person_name="",
        username="",
        clip_name_prefix="",
    )
    engine = recorder.Recorder(settings)
    probes = []
    events = []
    try:
        started = engine.start(MOMENT)
        events.append({"event": "start", "returned": bool(started)})
        if not started:
            return {"status": "failed", "events": events}
        child_pid = engine._child.pid if engine._child else 0
        clips = _wait_clips(day_folder, 1, timeout=15)
        events.append({"event": "screen_clip_observed", "clips": clips})
        probes.append(
            {
                "when": "screen_writer_active",
                "screen_namespace": _probe_screen_namespace(day_folder),
                "named_group_finish": _probe_finish(day_folder, "Alice"),
            }
        )
        stopped = engine.stop()
        events.append(
            {
                "event": "stop",
                "returned": bool(stopped),
                "child_exited": not _process_alive(child_pid),
            }
        )
        probes.append(
            {
                "when": "after_screen_writer_exit",
                "screen_namespace": _probe_screen_namespace(day_folder),
            }
        )
        passed = (
            probes[0]["screen_namespace"]["result"] == "busy"
            and probes[0]["named_group_finish"]["result"] == "acquired"
            and probes[1]["screen_namespace"]["result"] == "acquired"
        )
        return {
            "status": "passed" if passed else "failed",
            "events": events,
            "probes": probes,
            "retained_files": clips,
            "safe_disposal": "disposable root removed after run",
        }
    finally:
        try:
            engine.stop()
        except Exception:
            pass


def _case_shared_and_unenrolled(
    base: Path, store: str
) -> dict:
    results = {}
    shared_root = TEMP_ROOT / f"verify19-shared-{uuid.uuid4().hex[:8]}"
    shared_root.mkdir(parents=True)
    day = shared_root / DAY_FOLDER_NAME
    (day / "Alice").mkdir(parents=True)
    try:
        try:
            recording_exclusion.enroll_recording_root(str(shared_root))
        except recording_exclusion.RecordingExclusionUnavailable as error:
            message = str(error)
            results["shared_root"] = {
                "status": (
                    "passed"
                    if "share" in message.lower()
                    or "local" in message.lower()
                    else "failed"
                ),
                "error": message,
                "root": str(shared_root),
            }
        else:
            results["shared_root"] = {
                "status": "unverified",
                "note": (
                    "the temp folder was not published by a Windows share on "
                    "this machine, so no share-exposure refusal was exercised"
                ),
                "root": str(shared_root),
            }
    finally:
        shutil.rmtree(shared_root, ignore_errors=True)

    unenrolled_root = base / "root-unenrolled"
    unenrolled_day = unenrolled_root / DAY_FOLDER_NAME
    (unenrolled_day / "Alice").mkdir(parents=True)
    try:
        recording_exclusion.validate_recording_root_for_day_folder(
            str(unenrolled_day)
        )
    except recording_exclusion.RecordingRootNotEnrolled as error:
        results["unenrolled_root"] = {
            "status": "passed",
            "error": str(error),
            "root": str(unenrolled_root),
        }
    except recording_exclusion.RecordingExclusionUnavailable as error:
        results["unenrolled_root"] = {
            "status": "passed",
            "error": str(error),
            "root": str(unenrolled_root),
        }
    else:
        results["unenrolled_root"] = {
            "status": "failed",
            "note": "an unenrolled disposable root was accepted",
            "root": str(unenrolled_root),
        }
    results["status"] = (
        "passed"
        if results["shared_root"]["status"] == "passed"
        and results["unenrolled_root"]["status"] == "passed"
        else "failed"
    )
    return results


def _generate_media(ffmpeg: str, media_dir: Path) -> None:
    media_dir.mkdir(parents=True, exist_ok=True)
    command = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=160x120:rate=10:duration=40",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=48000:duration=40",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-g",
        "20",
        "-keyint_min",
        "20",
        "-sc_threshold",
        "0",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        "-f",
        "hls",
        "-hls_time",
        "2",
        "-hls_list_size",
        "0",
        "-hls_segment_filename",
        str(media_dir / "seg%03d.ts"),
        str(media_dir / "index.m3u8"),
    ]
    completed = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            "could not generate disposable HLS media: " + completed.stderr
        )


def _ffmpeg_info(ffmpeg: str) -> list:
    completed = subprocess.run(
        [ffmpeg, "-version"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    return [line for line in completed.stdout.splitlines() if line.strip()][:2]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", default="", help="write the JSON evidence here")
    parser.add_argument(
        "--root-base",
        default=r"C:\ProgramData",
        help="parent for the disposable unshared live root",
    )
    parser.add_argument("--ffmpeg", default="")
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--launcher-mode", default="")
    parser.add_argument("--root", default="")
    parser.add_argument("--store", default="")
    parser.add_argument("--marker", default="")
    parser.add_argument("--url", default="")
    args = parser.parse_args(argv)
    if args.launcher_mode:
        return _launcher_main(args)

    logging.basicConfig(level=logging.ERROR)
    ffmpeg = args.ffmpeg or shutil.which("ffmpeg") or ""
    if not ffmpeg or not os.path.isfile(ffmpeg):
        print("ffmpeg was not found; pass --ffmpeg PATH", file=sys.stderr)
        return 2
    run_id = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    base = Path(args.root_base) / f"OpenCode-19-09-{run_id}"
    scratch = TEMP_ROOT / f"verify19-scratch-{run_id}"
    media_dir = scratch / "media"
    store_dir = scratch / "control-store"
    base.mkdir(parents=True, exist_ok=False)
    store_dir.mkdir(parents=True)
    os.environ[recording_exclusion.CONTROL_STORE_ENV] = str(store_dir)
    evidence = {
        "ticket": "19-09 live Windows writer safety",
        "environment": {
            "run_at_utc": datetime.datetime.now(
                datetime.timezone.utc
            ).isoformat(timespec="seconds"),
            "platform": platform.platform(),
            "python": sys.version.splitlines()[0],
            "ffmpeg_path": ffmpeg,
            "ffmpeg_version": _ffmpeg_info(ffmpeg),
            "windows": platform.version(),
            "disposable_live_root_base": str(base),
            "control_store": str(store_dir),
            "generated_media_dir": str(media_dir),
            "windows_share_note": (
                "A disposable root under the usual user temp folder was "
                "refused by enrollment because Windows share 'user' exposes "
                "C:\\Users\\user. Enrolled live cases used the disposable "
                "ProgramData folder instead."
            ),
        },
        "cases": {},
        "unverified": [],
    }
    status = 0
    server = None
    try:
        _generate_media(ffmpeg, media_dir)
        evidence["environment"]["generated_media_files"] = sorted(
            item.name for item in media_dir.iterdir()
        )[:5] + ["..."]
        with SlowHlsServer(str(media_dir), delay=1.2) as server:
            evidence["cases"]["handle_inheritance_and_segment_opens"] = (
                _case_handle_inheritance(
                    base, ffmpeg, server.url, str(store_dir), 1.2
                )
            )
            evidence["cases"]["reconnect_after_actual_exit"] = _case_reconnect(
                base, ffmpeg, server.url, str(store_dir)
            )
            spot_root = str(base / "root-parent-prejob")
            os.makedirs(spot_root)
            recording_exclusion.enroll_recording_root(spot_root)
            spot_day = os.path.join(spot_root, DAY_FOLDER_NAME)
            evidence["cases"]["parent_death_before_job_assignment"] = (
                _case_parent_death(
                    base,
                    ffmpeg,
                    server.url,
                    str(store_dir),
                    "prejob",
                    root=spot_root,
                    day_folder=spot_day,
                )
            )
            job_root = str(base / "root-parent-job")
            os.makedirs(job_root)
            recording_exclusion.enroll_recording_root(job_root)
            job_day = os.path.join(job_root, DAY_FOLDER_NAME)
            evidence["cases"]["parent_death_after_job_assignment"] = (
                _case_parent_death(
                    base,
                    ffmpeg,
                    server.url,
                    str(store_dir),
                    "job",
                    root=job_root,
                    day_folder=job_day,
                )
            )
            evidence["cases"]["screen_recording_handle"] = (
                _case_screen_recording(
                    base, ffmpeg, server.url, str(store_dir)
                )
            )
        evidence["cases"]["controlled_reboot_boundary_process_kill"] = (
            _case_reboot_boundary(base, str(store_dir))
        )
        evidence["cases"]["shared_and_unenrolled_roots"] = (
            _case_shared_and_unenrolled(base, str(store_dir))
        )
        evidence["unverified"].append(
            "A real Windows OS restart was not performed; the controlled "
            "reboot boundary was simulated by hard process death and observed "
            "kernel handle release."
        )
        evidence["unverified"].append(
            "Live FFmpeg checks used generated HLS media and a local throttled "
            "HTTP fixture, not a real Telegram live stream."
        )
        for name, case in evidence["cases"].items():
            if case.get("status") != "passed":
                status = 1
    except Exception as error:
        evidence["error"] = f"{type(error).__name__}: {error}"
        status = 1
    finally:
        if not args.keep:
            # Every recorder child is stopped in each case; remove the
            # disposable root, control store and generated media.
            shutil.rmtree(base, ignore_errors=True)
            shutil.rmtree(scratch, ignore_errors=True)
            evidence["disposal"] = {
                "root_removed": not base.exists(),
                "scratch_removed": not scratch.exists(),
                "kept": False,
            }
        else:
            evidence["disposal"] = {
                "root_removed": False,
                "scratch_removed": False,
                "kept": True,
            }
    text = json.dumps(evidence, indent=2, sort_keys=True)
    if args.json:
        target = Path(args.json)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text + "\n", encoding="utf-8")
    print(text)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
