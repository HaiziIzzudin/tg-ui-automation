"""Combined checks for the final Recorder Operations guide and integration.

These tests use disposable roots, synthetic settings, fake children, fake
process tables and fake Windows restart requests. They never touch a real
`.env`, install a task, restart Windows, or modify real recordings.
"""
import datetime
import io
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import main
import record_streams
from core import cleanup_trigger
from core import day_folders
from core import handoff
from core import planned_reboot
from core import recorder
from core import recording_identity
from core import terminal_color
from core.recording_claims import RecordingClaimBook
from core.recording_identity import IDENTITY_CSV_NAME, RecordingIdentityBook
from core.schedule import parse_schedule, recording_day
from test_identity_csv import (
    Spawner,
    TZ_PLUS,
    make_clock,
    make_recorder_settings,
    read_csv,
    write_clip,
)
from test_planned_reboot import at, make_settings, outcome
from test_reboot_force_hung_workers import (
    FakeCleanupWorker,
    FakeHungWorker,
    FakeProcessTable,
    eligible_reboot,
    install_workers,
    register,
)
from test_recording_policy_farm import (
    FakeClock,
    at as policy_at,
    build_farm,
    document,
    listed,
    make_runtime,
)

SETTINGS_KEYS = {
    "TELEGRAM_PATH",
    "PRIMARY_WINDOW_TITLE",
    "SECOND_WINDOW_TITLE",
    "SCREEN_RESOLUTION",
    "SCREEN_ROTATION",
    "SCREEN_FIX_ENABLED",
    "CLICK_POINTS",
    "SECOND_WINDOW_SIZE",
    "SECOND_WINDOW_POS",
    "KILL_COOLDOWN_SECONDS",
    "SECOND_WINDOW_RETRY_LIMIT",
    "CLICK_RETRY_INTERVAL",
    "CLICK_DELAY_SECONDS",
    "WINDOW_RAISE_MODE",
    "LOG_LEVEL",
    "RECORD_MODE",
    "RECORD_STREAM_URL",
    "RECORD_LIST_ENABLED",
    "RECORDINGS_DIR",
    "FOLDER_PREFIX",
    "RECORD_CLIP_SECONDS",
    "RECORD_RECONNECT_SECONDS",
    "RECORD_FFMPEG_PATH",
    "RECORD_DISK_WARN_GB",
    "RECORD_DISK_STOP_GB",
    "IGNORE_DISK_CONSTRAINTS",
    "CLEANUP_TIME",
    "BROADCAST_ENABLED",
    "BROADCAST_OBS_HOST",
    "BROADCAST_OBS_PORT",
    "BROADCAST_OBS_PASSWORD",
    "BROADCAST_OBS_PATH",
    "STREAMS_URL",
    "STREAMS_POLL_SECONDS",
    "STREAMS_CLIP_SECONDS",
    "STREAMS_RECONNECT_SECONDS",
    "STREAMS_RETRY_LIMIT",
    "STREAMS_RETRY_RESET_SECONDS",
    "STREAMS_FFMPEG_PATH",
    "STREAMS_DISK_WARN_GB",
    "STREAMS_DISK_STOP_GB",
    "STREAMS_UNTRUNC_PATH",
    "STREAMS_POLICY_SOURCE",
    "STREAMS_POLICY_LOCAL_PATH",
    "STREAMS_POLICY_GITHUB_OWNER",
    "STREAMS_POLICY_GITHUB_REPO",
    "STREAMS_POLICY_GITHUB_PATH",
    "STREAMS_POLICY_GITHUB_REF",
    "STREAMS_POLICY_GITHUB_TOKEN",
    "STREAMS_POLICY_GITHUB_API_VERSION",
    "STREAMS_POLICY_CACHE_PATH",
    "STREAMS_POLICY_REFRESH_SECONDS",
    "STREAMS_POLICY_TIMEOUT_SECONDS",
    "STREAMS_POLICY_MAX_AGE_SECONDS",
    "STREAMS_POLICY_MAX_BYTES",
    "LONGEST_SIDE",
    "SHORTEST_SIDE",
    "VIDEO_BITRATE",
    "VIDEO_MAXRATE",
    "CLEANUP_EMPTY_CLIPS",
    "CLEANUP_PICTURELESS_DAY_FILE",
    "CLEANUP_THIN_DAYS",
    "CLEANUP_STRAY_DAY_FILE",
    "CLEANUP_LEFTOVER_ORIGINALS",
    "CLEANUP_GATE",
    "CLEANUP_GATE_COUNT",
    "CLEANUP_GATE_SETTLE_SECONDS",
    "CLEANUP_GATE_POLL_SECONDS",
    "WINDOWS_REBOOT_ENABLED",
    "WINDOWS_REBOOT_AFTER_DAYS",
    "WINDOWS_REBOOT_WINDOW_START",
    "WINDOWS_REBOOT_ALLOW_DURING_ALLOWED_PERIOD",
    "WINDOWS_REBOOT_FORCE_HUNG_WORKERS",
}


@pytest.fixture(autouse=True)
def recorder_boundaries(monkeypatch):
    monkeypatch.setattr(recorder, "choose_live_start_index", lambda url: -3)
    monkeypatch.setattr(recorder, "create_child_job", lambda: None)
    monkeypatch.setattr(recorder, "_children_job", recorder._ChildrenJobForRun())


# ---------------------------------------------------------------------------
# Guide / template / synthetic settings checks
# ---------------------------------------------------------------------------


class TestGuideAndTemplate:
    def test_example_env_represents_every_shipped_setting(self):
        text = (ROOT / "example.env").read_text(encoding="utf-8")
        found = set(re.findall(r"(?m)^#?\s*([A-Z][A-Z0-9_]*)=", text))
        assert found == SETTINGS_KEYS
        assert "SCREEN_FIX_ENABLED=true" in text
        assert "RECORD_MODE=off" in text
        assert "STREAMS_POLICY_SOURCE=off" in text
        assert "WINDOWS_REBOOT_ENABLED=false" in text
        # Secrets stay commented placeholders; only the example window title is
        # left active, exactly as before.
        active = [
            line for line in text.splitlines()
            if re.match(r"^[A-Z][A-Z0-9_]*=", line)
        ]
        assert active == ["SECOND_WINDOW_TITLE=YourTargetWindowTitle"]
        assert "your-obs-websocket-password-here" in text
        assert "github_pat_REPLACE_WITH_PRIVATE_TOKEN" in text

    def test_readme_has_eight_sections_in_order_and_settings(self):
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        headings = re.findall(r"(?m)^## ([1-8])\. (.+)$", text)
        assert [number for number, _title in headings] == [
            "1", "2", "3", "4", "5", "6", "7", "8"
        ]
        titles = " ".join(title.lower() for _number, title in headings)
        for phrase in (
            "start here",
            "first windows run",
            "desktop and schedule",
            "broadcast and recording",
            "cleanup",
            "one-off legacy work",
            "unattended windows",
            "settings and upgrade reference",
        ):
            assert phrase in titles
        for key in SETTINGS_KEYS:
            assert key in text, f"README is missing {key}"
        assert "termux/README.md" in text
        for target in re.findall(r"\[[^\]]+\]\(([^)]+)\)", text):
            if "://" in target or target.startswith("#"):
                continue
            assert (ROOT / target).exists(), target

    def test_synthetic_env_loaded_keys_and_values_survive_comment_shortening(
        self, tmp_path
    ):
        original = (
            "# old long comment about screen\n"
            "# another old comment\n"
            "SCREEN_FIX_ENABLED=true\n"
            "RECORD_MODE=off\n"
            "FOLDER_PREFIX=Clips\n"
            'BROADCAST_OBS_PASSWORD="placeholder with spaces"\n'
            "STREAMS_POLICY_SOURCE=local\n"
            "STREAMS_POLICY_LOCAL_PATH=C:\\Automation\\policy.json\n"
            "WINDOWS_REBOOT_AFTER_DAYS=0.5\n"
            "SECOND_WINDOW_TITLE=Title With Spaces\n"
        )
        shortened = (
            "# Screen Fix switch (default true)\n"
            "# Recording mode (default off)\n"
            "SCREEN_FIX_ENABLED=true\n"
            "RECORD_MODE=off\n"
            "# Day Folder prefix (default empty)\n"
            "FOLDER_PREFIX=Clips\n"
            "# OBS password placeholder only\n"
            'BROADCAST_OBS_PASSWORD="placeholder with spaces"\n'
            "# Policy source and local path\n"
            "STREAMS_POLICY_SOURCE=local\n"
            "STREAMS_POLICY_LOCAL_PATH=C:\\Automation\\policy.json\n"
            "# Reboot minimum uptime in days\n"
            "WINDOWS_REBOOT_AFTER_DAYS=0.5\n"
            "# Exact second window title\n"
            "SECOND_WINDOW_TITLE=Title With Spaces\n"
        )
        before = dotenv_values(stream=io.StringIO(original))
        after = dotenv_values(stream=io.StringIO(shortened))
        assert before == after
        assert before["BROADCAST_OBS_PASSWORD"] == "placeholder with spaces"
        assert before["WINDOWS_REBOOT_AFTER_DAYS"] == "0.5"
        assert before["SECOND_WINDOW_TITLE"] == "Title With Spaces"
        assert not (tmp_path / ".env").exists()


# ---------------------------------------------------------------------------
# Cross-feature integration checks
# ---------------------------------------------------------------------------


class TestDatedMidnightTail:
    @pytest.mark.parametrize(
        "schedule_text, expected_day, expected_clip_date",
        [
            ('{"16 nov": ["22:00-02:00"]}', datetime.date(2026, 11, 16), "20261116"),
            (
                '{"16 nov": ["22:00-02:00"], "17 nov": []}',
                datetime.date(2026, 11, 17),
                "20261117",
            ),
        ],
    )
    def test_midnight_tail_matches_clip_folder_and_csv(
        self, tmp_path, monkeypatch, schedule_text, expected_day, expected_clip_date
    ):
        schedule = parse_schedule(schedule_text)
        moment = datetime.datetime(
            2026, 11, 17, 0, 30, 5, 123456, tzinfo=TZ_PLUS
        )
        # Reloading and fresh parsing give the same answer for the same moment.
        local_moment = moment.replace(tzinfo=None)
        assert recording_day(schedule, local_moment) == expected_day
        assert (
            recording_day(parse_schedule(schedule_text), local_moment)
            == expected_day
        )
        make_clock(monkeypatch, moment)
        folder = Path(
            day_folders.clip_folder_path(
                str(tmp_path), "", expected_day, "Alif_Naim"
            )
        )
        clip_name = f"Alif_Naim_{expected_clip_date}_003005.mp4"
        spawner = Spawner(
            [lambda child, command: write_clip(folder, clip_name, 20)]
        )
        monkeypatch.setattr(recorder.subprocess, "Popen", spawner)
        settings = make_recorder_settings(
            tmp_path,
            username="Alif Naim",
            clean="Alif_Naim",
            user_id="123",
            day_rule=lambda value: recording_day(schedule, value),
        )
        rec = recorder.Recorder(settings)
        assert rec.start(local_moment) is True
        rec.supervise(local_moment + datetime.timedelta(seconds=1))
        rec.stop()

        day_folder = Path(
            day_folders.day_folder_path(
                str(tmp_path), "", expected_day
            )
        )
        other = datetime.date(2026, 11, 17 if expected_day.day == 16 else 16)
        assert day_folder.is_dir()
        assert not Path(
            day_folders.day_folder_path(str(tmp_path), "", other)
        ).exists()
        assert (folder / clip_name).is_file()
        rows = read_csv(day_folder)
        assert rows[0] == [
            "recording_date",
            "started_at",
            "telegram_user_id",
            "username",
            "first_clip",
        ]
        assert len(rows) == 2
        assert rows[1][0] == expected_day.isoformat()
        assert rows[1][1] == "2026-11-17T00:30:05.123456+05:30"
        assert rows[1][2] == "123"
        assert rows[1][3] == "Alif Naim"
        assert rows[1][4] == f"Alif_Naim/{clip_name}"
        # No ID in any media filename.
        assert not any("123" in path.name for path in folder.iterdir())


class TestPolicyExclusionAndCleanupOffer:
    def test_valid_exclusion_stops_recording_without_absence_or_cleanup_offer(self):
        clock = FakeClock(0.0)
        runtime = make_runtime(clock=clock, doc=document())
        farm, factory, claims = build_farm(runtime=runtime)
        schedule = parse_schedule('{"all": ["00:00-23:59"]}')
        trigger = cleanup_trigger.CleanupTrigger()
        moment = policy_at(10 * 3600)
        assert trigger.consider(
            moment, schedule, "follow-schedule", datetime.time(4, 0)
        ) is None

        farm.cycle(moment, [listed("Jevv", telegram_user_id="123")])
        assert factory.made[0].is_running()
        assert len(factory.made) == 1

        runtime.accept_document(document(deny_ids=["123"]), at=clock.now)
        # Even an unreadable Stream List closes the active child normally.
        farm.cycle(moment + datetime.timedelta(seconds=5), None)
        engine = factory.made[0]
        assert engine.stops == 1
        assert not engine.is_running()
        assert len(factory.made) == 1  # no duplicate child
        assert len(claims.claims) == 1  # claim kept
        assert farm._people["Jevv"].misses == 0  # not absence
        assert not farm._people["Jevv"].closure_pending
        # Policy exclusion is neither a Schedule exit nor a cleanup offer.
        assert trigger.consider(
            moment + datetime.timedelta(seconds=5),
            schedule,
            "follow-schedule",
            datetime.time(4, 0),
        ) is None


class TestRebootWithRecorderCsvAndCleanup:
    @pytest.fixture
    def reboot_isolated(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TGUI_HANDOFF_STATE_DIR", str(tmp_path / "handoff"))
        monkeypatch.setattr(main, "_reboot_runtime_state", {"config": None})
        monkeypatch.setattr(main, "_reboot_clock_override", None)
        monkeypatch.setattr(main, "_reboot_force_runtime", {})
        monkeypatch.setattr(main, "_recorder", None)
        monkeypatch.setattr(main, "_broadcaster", None)
        monkeypatch.setattr(main, "_list_recorder", None)
        monkeypatch.setattr(main, "_cleanup_child", None)
        monkeypatch.setattr(main, "_screen_at_launch", None)
        monkeypatch.setattr(main, "_cleanup_trigger", None)
        monkeypatch.setattr(main, "_last_scale_factor", None)
        monkeypatch.setattr(
            handoff,
            "scan_supported_writers",
            lambda owned_pids=(), supported_names=(): handoff.WriterScan(
                True, (), ""
            ),
        )
        table = FakeProcessTable()
        monkeypatch.setattr(handoff, "psutil", table)
        return table

    def _make_state(self, tmp_path):
        output = tmp_path / "Recordings"
        day = datetime.date(2026, 1, 5)
        claims = RecordingClaimBook(str(output), "")
        prepared = claims.prepare(day, "Alice", "Alice")
        assert prepared.ok
        book = RecordingIdentityBook(str(output), claim_book=claims)
        day_folder = Path(book.day_folder_path(day))
        os.makedirs(day_folder, exist_ok=True)
        person_folder = day_folder / "Alice"
        person_folder.mkdir(exist_ok=True)
        started = recording_identity.format_started_at(
            datetime.datetime.now().astimezone()
        )
        first = book.begin_attempt(day, "Alice", "123", started, str(day_folder))
        confirmed = book.confirm_attempt(first, "Alice/Alice_1.mp4")
        assert confirmed.event_durable and confirmed.published
        second = book.begin_attempt(day, "Alice", "123", started, str(day_folder))
        partial = person_folder / "Alice_20260105_230000.mp4"
        partial.write_bytes(b"partial clip bytes")
        note = day_folder / "cleanup-day.txt"
        note.write_text("SKIPPED Alice/a.mp4  pending\n", encoding="utf-8")
        pending_original = day_folder / "Alice" / "Alice_20260105_220000.mp4"
        pending_original.write_bytes(b"pending original")
        return {
            "day": day,
            "claims": claims,
            "book": book,
            "day_folder": day_folder,
            "partial": partial,
            "note": note,
            "pending": pending_original,
            "csv": day_folder / IDENTITY_CSV_NAME,
            "second": second,
            "csv_row": ["2026-01-05", started, "123", "Alice", "Alice/Alice_1.mp4"],
        }

    def _claim_files(self, tmp_path):
        return sorted(
            str(path.relative_to(tmp_path))
            for path in (tmp_path / "Recordings" / ".list_recorder_claims").rglob("*.json")
        )

    @pytest.mark.parametrize(
        "mode, result_kind, expected_result, expected_phase, normal_work",
        [
            ("clean", "accepted", "held", "accepted", False),
            ("forced", "accepted", "held", "accepted", False),
            ("forced", "failed", None, "failed", True),
            ("forced", "uncertain", "held", "submitting", False),
        ],
    )
    def test_handoff_preserves_csv_clips_pending_work_and_single_writer(
        self,
        monkeypatch,
        tmp_path,
        reboot_isolated,
        mode,
        result_kind,
        expected_result,
        expected_phase,
        normal_work,
    ):
        table = reboot_isolated
        state = self._make_state(tmp_path)
        mocks, cfg, runner = eligible_reboot(monkeypatch, tmp_path)
        if result_kind == "accepted":
            runner.return_value = outcome("accepted")
        elif result_kind == "failed":
            runner.return_value = outcome("failed", "Windows refused", 5)
        else:
            runner.return_value = outcome("uncertain", "the command timed out")

        csv_before = state["csv"].read_bytes()
        partial_before = state["partial"].read_bytes()
        note_before = state["note"].read_text(encoding="utf-8")
        pending_before = state["pending"].read_bytes()
        claims_before = self._claim_files(tmp_path)

        flush_calls = {"n": 0}

        def flush_identity():
            flush_calls["n"] += 1
            return state["book"].retry_publish(state["day"])

        if mode == "clean":
            rec_proc, rec_identity = register(table, 6100, 1100.0)
            rec = FakeHungWorker(rec_identity, stop_ok=True)
            rec.flush_identity = flush_identity
            cleanup_proc, cleanup_identity = register(table, 6101, 1101.0)
            cleanup = FakeHungWorker(cleanup_identity, stop_ok=True)
            # Clean workers leave their processes stopped; simulated table is
            # only needed for positive identity checks.
            rec_proc.alive = False
            cleanup_proc.alive = False
            install_workers(monkeypatch, recorder=rec, cleanup=cleanup)
        else:
            rec_proc, rec_identity = register(table, 6200, 1200.0)
            rec = FakeHungWorker(rec_identity)
            rec.flush_identity = flush_identity
            cleanup_proc, cleanup_identity = register(table, 6201, 1201.0)
            cleanup = FakeCleanupWorker(cleanup_identity, state["day_folder"])
            handoff.record_worker_checkpoint(
                "daily_cleanup",
                safe=True,
                identity=cleanup_identity,
                phase="boundary",
                day_folder=str(state["day_folder"]),
            )
            install_workers(monkeypatch, recorder=rec, cleanup=cleanup)

        result = main.run_monitor_cycle(None, moment=at(5, 0))

        assert result == expected_result
        runner.assert_called_once()
        if normal_work:
            assert mocks["update_recording"].called
        else:
            assert not mocks["update_recording"].called
        handoff_state = handoff.HandoffStateStore().read().state
        assert handoff_state["phase"] == expected_phase
        if mode == "forced":
            kinds = {item["kind"] for item in handoff_state["forced_stops"]}
            assert {"recorder", "cleanup"} <= kinds
            assert not rec_proc.alive and not cleanup_proc.alive
            assert not rec.is_running() and not cleanup.is_running()
            assert handoff_state["recovery"]
        else:
            assert "forced_stops" not in handoff_state or not handoff_state["forced_stops"]

        # Attributable CSV and confirmed events survive intact; no new row was
        # fabricated for the unconfirmed partial Clip.
        assert state["csv"].read_bytes() == csv_before
        assert len(state["book"].confirmed_events(state["day"])) == 1
        rows = read_csv(state["day_folder"])
        assert rows[1] == state["csv_row"]
        attempt_path = (
            Path(state["book"]._attempts_dir(state["day"]))
            / (state["second"].attempt_id + ".json")
        )
        attempt_text = attempt_path.read_text(encoding="utf-8")
        assert '"status":"pending"' in attempt_text or '"status":"unconfirmed"' in attempt_text
        # Partial Clip, pending cleanup note and Original are untouched.
        assert state["partial"].read_bytes() == partial_before
        assert state["note"].read_text(encoding="utf-8") == note_before
        assert state["pending"].read_bytes() == pending_before
        assert "COMPLETE" not in state["note"].read_text(encoding="utf-8")
        # One writer per claim: no extra claim or duplicate confirmed event.
        assert self._claim_files(tmp_path) == claims_before
        if mode == "clean":
            assert flush_calls["n"] >= 1


class TestLauncherDuplicateGuard:
    @pytest.mark.skipif(
        sys.platform != "win32",
        reason="The visible launcher and shared instance guard are Windows-only.",
    )
    def test_foreground_launcher_and_shared_duplicate_guard(self, tmp_path):
        from test_visible_launcher import make_checkout, make_fake_venv, run_launcher

        checkout = make_checkout(tmp_path, name="checkout with spaces")
        make_fake_venv(checkout / ".venv")
        fake_main = r'''
import os, sys, time
sys.path.insert(0, os.environ["INTEGRATION_REPO"])
site = os.environ.get("INTEGRATION_SITE")
if site:
    sys.path.insert(0, site)
from core import handoff
guard = handoff.SingleInstanceGuard.acquire()
if guard is None:
    sys.exit(1)
try:
    with open(os.environ["FIRST_READY"], "w", encoding="utf-8") as handle:
        handle.write("ready")
    deadline = time.time() + 20
    while not os.path.exists(os.environ["RELEASE_FILE"]) and time.time() < deadline:
        time.sleep(0.05)
finally:
    guard.release()
sys.exit(0)
'''
        (checkout / "main.py").write_text(fake_main, encoding="utf-8")
        ready = tmp_path / "first-ready.txt"
        release = tmp_path / "release-first.txt"
        local = tmp_path / "localappdata"
        import sysconfig

        site = sysconfig.get_paths()["purelib"]
        base_env = os.environ.copy()
        base_env.update(
            {
                "TGUI_HANDOFF_STATE_DIR": str(tmp_path / "handoff"),
                "LOCALAPPDATA": str(local),
                "INTEGRATION_REPO": str(ROOT),
                "INTEGRATION_SITE": site,
                "FIRST_READY": str(ready),
                "RELEASE_FILE": str(release),
            }
        )
        other = tmp_path / "some other folder"
        other.mkdir()
        comspec = base_env.get("COMSPEC", r"C:\Windows\System32\cmd.exe")
        inner = subprocess.list2cmdline([str(checkout / "launch-automator.cmd")])
        command = f'"{comspec}" /d /c "{inner}"'
        first = subprocess.Popen(
            command,
            cwd=str(other),
            env=base_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        deadline = time.time() + 15
        while not ready.exists() and time.time() < deadline:
            if first.poll() is not None:
                break
            time.sleep(0.05)
        assert ready.exists(), (
            f"first launcher exit={first.poll()} "
            f"stderr={first.stderr.read() if first.poll() is not None else ''}"
        )

        second = run_launcher(
            checkout / "launch-automator.cmd",
            cwd=other,
            extra_env={
                "TGUI_HANDOFF_STATE_DIR": str(tmp_path / "handoff"),
                "LOCALAPPDATA": str(local),
                "INTEGRATION_REPO": str(ROOT),
                "INTEGRATION_SITE": site,
                "FIRST_READY": str(ready),
                "RELEASE_FILE": str(release),
            },
            timeout=30,
        )
        assert second.returncode == 1
        release.write_text("go", encoding="utf-8")
        out, err = first.communicate(timeout=20)
        assert first.returncode == 0, (out, err)
        assert (local / "tg-ui-automation" / "launcher-startup.log").is_file()


class TestConsoleAndAndroidBoundary:
    @pytest.mark.skipif(sys.platform != "win32", reason="Windows console accents.")
    def test_console_accents_and_android_bundle_boundary(self, monkeypatch):
        class FakeStream(io.StringIO):
            def isatty(self):
                return True

        monkeypatch.delenv("NO_COLOR", raising=False)
        monkeypatch.delenv("TERM", raising=False)
        console = FakeStream()
        colored = terminal_color.colorize_text("Ready to clean.", console)
        assert "\x1b[" in colored
        assert "\x1b[0m" in colored
        plain = terminal_color.colorize_text("Ready to clean.", FakeStream())

        monkeypatch.setenv("NO_COLOR", "1")
        assert "\x1b[" not in terminal_color.colorize_text(
            "Ready to clean.", console
        )
        monkeypatch.delenv("NO_COLOR", raising=False)

        # Android has no console color even on a terminal-like stream and the
        # allowlisted bundle excludes Windows-only modules and launcher files.
        monkeypatch.setattr(terminal_color.sys, "platform", "android")
        assert "\x1b[" not in terminal_color.colorize_text(
            "Ready to clean.", console
        )
        manifest = (ROOT / "termux" / "bundle-manifest.txt").read_text(
            encoding="utf-8"
        )
        for forbidden in (
            "colorama",
            "terminal_color.py",
            "launch-automator.cmd",
            "handoff.py",
            "planned_reboot.py",
            "main.py",
            "record_streams.py",
            "example.env",
        ):
            assert forbidden not in manifest
        assert "termux/README.md" in (ROOT / "README.md").read_text(
            encoding="utf-8"
        )
