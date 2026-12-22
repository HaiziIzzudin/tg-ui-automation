"""Tests for the List Recorder program.

The farm is driven with fake recorder engines, fake free space, and hand-written
Stream List entries: no recorder program is spawned, no stream is opened, no
network request is made, nothing is read from a real disk, and nothing sleeps.
``main`` is exercised through patched boundaries so its exit codes and its
Ctrl+C path can be checked without running the loop for real.
"""
import datetime
import json
import logging
import signal
import sys
from pathlib import Path

import pytest

# Add the parent directory to sys.path so we can import record_streams
sys.path.insert(0, str(Path(__file__).parent.parent))

import record_streams
from core import recorder, stream_list
from record_streams import ListRecorderFarm
from core.recorder import (
    STATUS_DISK_STOP,
    STATUS_GAVE_UP,
    STATUS_RUNNING,
    STATUS_STOPPED,
    STATUS_WAITING,
)
from core.stream_list import ListedStream
from core.recording_claims import ClaimLookup, ClaimResult
from core.streams_config import StreamsSettings
from core.schedule import parse_schedule

GB = 1024 ** 3

# 2024-01-01 is a Monday; moments are offsets from it, on the local clock.
_MONDAY = datetime.datetime(2024, 1, 1)


def at(seconds: int = 0) -> datetime.datetime:
    """A fixed moment used to drive the cycles."""
    return _MONDAY + datetime.timedelta(seconds=seconds)


def listed(
    name: str, address: str = "http://bridge.test/1/camera.m3u8"
) -> ListedStream:
    """One hand-written Stream List entry."""
    return ListedStream(username=name, stream=address)


def make_settings(**overrides) -> StreamsSettings:
    """Settings with the PRD defaults, overridable per test."""
    values = dict(
        list_url="http://127.0.0.1:8479/",
        poll_seconds=5.0,
        output_dir=r"D:\Clips",
        clip_seconds=900,
        reconnect_seconds=5.0,
        retry_limit=2,
        retry_reset_seconds=120.0,
        ffmpeg_path="ffmpeg",
        disk_warn_gb=10.0,
        disk_stop_gb=2.0,
        log_level="INFO",
    )
    values.update(overrides)
    return StreamsSettings(**values)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeRecorder:
    """A recorder stand-in that remembers every call the farm makes.

    ``start_ok`` decides what a start does. ``idle_status`` is what is
    reported while no child is running, so a test can put the engine in the
    state it wants: stopped, waiting-to-retry, gave-up, or disk-stop.
    """

    def __init__(self, settings, start_ok=True):
        self.settings = settings
        self.start_ok = start_ok
        self.running = False
        self.idle_status = STATUS_STOPPED
        self.starts = []
        self.stops = 0
        self.disk_stops = 0
        self.supervisions = []

    def start(self, moment):
        self.starts.append(moment)
        if self.start_ok:
            self.running = True
            return True
        self.running = False
        self.idle_status = STATUS_STOPPED
        return False

    def stop(self):
        self.stops += 1
        self.running = False
        self.idle_status = STATUS_STOPPED
        return True

    def stop_for_disk(self):
        self.disk_stops += 1
        self.running = False
        self.idle_status = STATUS_DISK_STOP
        return True

    def supervise(self, moment):
        self.supervisions.append(moment)

    def is_running(self):
        return self.running

    def status(self):
        if self.running:
            return STATUS_RUNNING
        return self.idle_status


class FakeRecorderFactory:
    """Builds :class:`FakeRecorder` engines and keeps the ones it made."""

    def __init__(self, start_ok=True):
        self.start_ok = start_ok
        self.made = []

    def __call__(self, settings):
        engine = FakeRecorder(settings, self.start_ok)
        self.made.append(engine)
        return engine


class FakeFreeSpace:
    """Answers free bytes for the Clips folder, and remembers it was asked."""

    def __init__(self, gigabytes=50.0):
        self.gigabytes = gigabytes
        self.reads = 0

    def __call__(self, folder):
        self.reads += 1
        return int(self.gigabytes * GB)


class FakeClaimBook:
    """An in-memory stand-in for the durable claim book.

    It follows the same rules the real book follows: a valid existing claim
    wins, a claimed name cannot be used by another exact username that day,
    and a rejected username is held without an engine.
    """

    def __init__(self):
        self.claims = {}
        self.prepare_calls = []
        self.lookup_calls = []
        self.reject = {}
        self.held_reasons = {}

    def lookup(self, recording_day, username):
        self.lookup_calls.append((recording_day, username))
        if username in self.reject:
            return ClaimLookup(
                "incomplete", reason=self.reject[username]
            )
        claim = self.claims.get((recording_day, username))
        if claim is None:
            return ClaimLookup("missing")
        return ClaimLookup("valid", claim=claim)

    def claimed_clean_names(self, recording_day):
        return {
            claim.clean_name
            for (day, _username), claim in self.claims.items()
            if day == recording_day
        }

    def prepare(self, recording_day, username, clean_name):
        self.prepare_calls.append((recording_day, username, clean_name))
        if username in self.reject:
            return ClaimResult(False, reason=self.reject[username])
        existing = self.claims.get((recording_day, username))
        if existing is not None:
            return ClaimResult(True, claim=existing)
        for (day, other), claim in self.claims.items():
            if day == recording_day and other != username and claim.clean_name == clean_name:
                return ClaimResult(
                    False,
                    reason=(
                        f"The Person Folder '{clean_name}' is already claimed for "
                        f"exact username {other!r}; held."
                    ),
                )
        claim = _MakeClaim(recording_day, username, clean_name)
        self.claims[(recording_day, username)] = claim
        return ClaimResult(True, claim=claim)

    def verify(self, claim):
        return True, ""

    def reserve_clip(self, *args, **kwargs):
        return ClaimResult(True)


class _MakeClaim:
    def __init__(self, recording_day, username, clean_name):
        self.recording_day = recording_day
        self.username = username
        self.clean_name = clean_name
        self.folder_path = rf"D:\Clips\{recording_day.strftime('%Y%m%d')}\{clean_name}"
        self.folder_device = 1
        self.folder_inode = 1


def build_farm(free_gb=50.0, start_ok=True, settings=None, claim_book=None):
    """Return ``(farm, factory, free_space)`` wired with fakes."""
    settings = settings or make_settings()
    factory = FakeRecorderFactory(start_ok)
    free = FakeFreeSpace(free_gb)
    farm = ListRecorderFarm(
        settings,
        recorder_factory=factory,
        free_space_bytes=free,
        claim_book=claim_book or FakeClaimBook(),
    )
    return farm, factory, free


def messages(caplog):
    """Every captured log message, oldest first."""
    return [record.getMessage() for record in caplog.records]


def count_lines(caplog):
    """The running-count lines only, so other 'recording' lines do not count."""
    markers = (
        "person is recording",
        "people are recording",
        "List Recordings are running",
    )
    return [
        text for text in messages(caplog) if any(marker in text for marker in markers)
    ]


# ---------------------------------------------------------------------------
# The shape of the farm and what it hands the engine
# ---------------------------------------------------------------------------

class TestEngineSettings:
    """Each person gets their own engine, led by their Clean Name."""

    def test_the_farm_has_the_documented_surface(self):
        farm, _factory, _free = build_farm()

        assert callable(farm.cycle)
        assert callable(farm.stop_all)
        assert callable(record_streams.main)

    def test_the_engine_gets_the_clean_name_prefix_and_the_settings(self):
        farm, factory, _free = build_farm()

        farm.cycle(
            at(0), [listed("Alif Naim", "http://bridge.test/8198214155/camera.m3u8")]
        )

        engine_settings = factory.made[0].settings
        assert engine_settings.clip_name_prefix == "Alif_Naim_"
        assert engine_settings.person_name == "Alif_Naim"
        assert engine_settings.stream_url == "http://bridge.test/8198214155/camera.m3u8"
        assert engine_settings.output_dir == r"D:\Clips"
        assert engine_settings.clip_seconds == 900
        assert engine_settings.reconnect_seconds == 5.0
        assert engine_settings.ffmpeg_path == "ffmpeg"
        assert engine_settings.retry_limit == 2
        assert engine_settings.retry_reset_seconds == 120.0

    def test_the_engines_are_given_the_farms_day_rule(self):
        # The day rule is the farm's answer to "which Recording Day does this
        # moment belong to?". Every engine gets it so the recorder can decide
        # the Day Folder at each start.
        def rule(moment):
            return moment.date()

        factory = FakeRecorderFactory()
        farm = ListRecorderFarm(
            make_settings(),
            recorder_factory=factory,
            free_space_bytes=FakeFreeSpace(),
            recording_day_rule=rule,
            claim_book=FakeClaimBook(),
        )

        farm.cycle(at(0), [listed("Jevv")])

        assert factory.made[0].settings.recording_day_rule is rule

    def test_the_free_space_read_asks_for_the_clips_folder(self):
        calls = []
        farm = ListRecorderFarm(
            make_settings(output_dir=r"D:\Clips"),
            recorder_factory=FakeRecorderFactory(),
            free_space_bytes=lambda folder: calls.append(folder) or 50 * GB,
            claim_book=FakeClaimBook(),
        )

        farm.cycle(at(0), [])

        assert calls == [r"D:\Clips"]

    def test_two_display_names_that_clean_the_same_get_different_prefixes(self):
        farm, factory, _free = build_farm()

        farm.cycle(at(0), [listed("a b"), listed("a_b")])

        prefixes = [engine.settings.clip_name_prefix for engine in factory.made]
        assert prefixes == ["a_b_", "a_b_2_"]

    def test_the_person_folder_sits_inside_that_days_day_folder(self):
        farm, factory, _free = build_farm()

        farm.cycle(at(0), [listed("Alif Naim")])

        engine_settings = factory.made[0].settings
        folder = recorder.clip_folder_for(engine_settings, at(0).date())
        assert folder == r"D:\Clips\20240101\Alif_Naim"
        assert folder.rsplit("\\", 1)[-1] == engine_settings.person_name

    def test_the_folder_prefix_leads_the_day_folder(self):
        settings = make_settings(output_dir=r"D:\Clips", folder_prefix="Clips")

        engine_settings = record_streams.build_engine_settings(
            settings, "http://bridge.test/1/camera.m3u8", "Jevv"
        )

        folder = recorder.clip_folder_for(engine_settings, at(0).date())
        assert folder == r"D:\Clips\Clips-20240101\Jevv"

    def test_an_empty_folder_prefix_has_no_leading_dash(self):
        settings = make_settings(output_dir=r"D:\Clips", folder_prefix="")

        engine_settings = record_streams.build_engine_settings(
            settings, "http://bridge.test/1/camera.m3u8", "Jevv"
        )

        folder = recorder.clip_folder_for(engine_settings, at(0).date())
        assert folder == r"D:\Clips\20240101\Jevv"

    def test_a_name_clash_gives_the_second_person_their_own_folder_too(self):
        farm, factory, _free = build_farm()

        farm.cycle(at(0), [listed("a b"), listed("a_b")])

        folders = [
            recorder.clip_folder_for(engine.settings, at(0).date())
            for engine in factory.made
        ]
        assert folders == [r"D:\Clips\20240101\a_b", r"D:\Clips\20240101\a_b_2"]

    def test_an_empty_name_keeps_the_day_folders_top_level(self):
        settings = make_settings(output_dir=r"D:\Clips")

        engine_settings = record_streams.build_engine_settings(
            settings, "http://bridge.test/1/camera.m3u8"
        )

        assert engine_settings.person_name == ""
        assert engine_settings.clip_name_prefix == ""
        folder = recorder.clip_folder_for(engine_settings, at(0).date())
        assert folder == r"D:\Clips\20240101"

    def test_a_failed_start_never_falls_back_to_the_shared_folder(self, caplog):
        caplog.set_level(logging.WARNING)
        farm, factory, _free = build_farm(start_ok=False)

        farm.cycle(at(0), [listed("Jevv")])
        farm.cycle(at(5), [listed("Jevv")])
        farm.cycle(at(10), [listed("Jevv")])

        folders = [
            recorder.clip_folder_for(engine.settings, at(0).date())
            for engine in factory.made
        ]
        assert folders
        assert all(folder == r"D:\Clips\20240101\Jevv" for folder in folders)
        assert any("giving up" in text for text in messages(caplog))

    def test_one_engine_is_made_per_person(self):
        farm, factory, _free = build_farm()

        farm.cycle(at(0), [listed("Jevv"), listed("noww")])

        assert len(factory.made) == 2
        assert [engine.settings.clip_name_prefix for engine in factory.made] == [
            "Jevv_",
            "noww_",
        ]

    def test_the_default_engine_is_the_real_recorder(self, monkeypatch):
        made = []

        class RecordingEngine(FakeRecorder):
            def __init__(self, settings):
                super().__init__(settings)
                made.append(self)

        # The default factory is looked up when the farm is built, so replacing
        # the module value keeps the real program out of the test.
        monkeypatch.setattr(record_streams, "Recorder", RecordingEngine)
        farm = ListRecorderFarm(
            make_settings(),
            free_space_bytes=FakeFreeSpace(),
            claim_book=FakeClaimBook(),
        )

        farm.cycle(at(0), [listed("Jevv")])

        assert len(made) == 1
        assert made[0].settings.clip_name_prefix == "Jevv_"


# ---------------------------------------------------------------------------
# People appearing and staying
# ---------------------------------------------------------------------------

class TestStartingPeople:
    """A new person is started once; a listed person is left alone."""

    def test_a_new_person_is_started_once(self, caplog):
        caplog.set_level(logging.DEBUG)
        farm, factory, _free = build_farm()

        farm.cycle(at(0), [listed("Jevv")])

        assert len(factory.made) == 1
        assert factory.made[0].starts == [at(0)]
        assert any(
            "List Recording started for Jevv" in text for text in messages(caplog)
        )

    def test_a_person_still_listed_is_not_restarted(self):
        farm, factory, _free = build_farm()

        farm.cycle(at(0), [listed("Jevv")])
        farm.cycle(at(5), [listed("Jevv")])
        farm.cycle(at(10), [listed("Jevv")])

        assert len(factory.made) == 1
        assert factory.made[0].starts == [at(0)]


# ---------------------------------------------------------------------------
# Absence Grace
# ---------------------------------------------------------------------------

class TestAbsenceGrace:
    """One missing reply is not proof; two in a row are."""

    def test_one_missing_reply_keeps_the_recording(self, caplog):
        caplog.set_level(logging.DEBUG)
        farm, factory, _free = build_farm()

        farm.cycle(at(0), [listed("Jevv")])
        engine = factory.made[0]
        farm.cycle(at(5), [])

        assert engine.stops == 0
        assert engine.is_running()
        assert any(
            record.levelno == logging.DEBUG
            and "missing from the Stream List once" in record.getMessage()
            for record in caplog.records
        )

    def test_two_missing_replies_stop_the_recording(self, caplog):
        caplog.set_level(logging.DEBUG)
        farm, factory, _free = build_farm()

        farm.cycle(at(0), [listed("Jevv")])
        engine = factory.made[0]
        farm.cycle(at(5), [])
        farm.cycle(at(10), [])

        assert engine.stops == 1
        assert not engine.is_running()
        assert any("left the Stream List" in text for text in messages(caplog))

    def test_a_return_after_two_misses_starts_a_fresh_recording(self):
        farm, factory, _free = build_farm()

        farm.cycle(at(0), [listed("Jevv")])
        farm.cycle(at(5), [])
        farm.cycle(at(10), [])
        farm.cycle(at(15), [listed("Jevv")])

        assert len(factory.made) == 2
        assert factory.made[1].starts == [at(15)]
        assert factory.made[1].settings.clip_name_prefix == "Jevv_"

    def test_a_miss_is_forgotten_when_the_person_comes_back(self):
        farm, factory, _free = build_farm()

        farm.cycle(at(0), [listed("Jevv")])
        farm.cycle(at(5), [])
        farm.cycle(at(10), [listed("Jevv")])
        farm.cycle(at(15), [])

        engine = factory.made[0]
        assert engine.stops == 0
        assert engine.is_running()
        assert len(factory.made) == 1


# ---------------------------------------------------------------------------
# A changed stream address
# ---------------------------------------------------------------------------

class TestAddressChange:
    """A new address means a fresh child, with its counters cleared."""

    def test_a_changed_address_stops_the_old_recorder_and_starts_a_new_one(
        self, caplog
    ):
        caplog.set_level(logging.DEBUG)
        farm, factory, _free = build_farm()

        farm.cycle(at(0), [listed("Jevv", "http://bridge.test/1/camera.m3u8")])
        old = factory.made[0]
        farm.cycle(at(5), [listed("Jevv", "http://bridge.test/2/camera.m3u8")])
        new = factory.made[1]

        assert old.stops == 1
        assert not old.is_running()
        assert new.starts == [at(5)]
        assert new.settings.stream_url == "http://bridge.test/2/camera.m3u8"
        assert new.settings.clip_name_prefix == "Jevv_"
        assert any(
            "stream address for Jevv changed" in text for text in messages(caplog)
        )

    def test_a_changed_address_starts_at_once_and_resets_the_wait(self):
        farm, factory, _free = build_farm(start_ok=False)

        farm.cycle(at(0), [listed("Jevv", "http://bridge.test/1/camera.m3u8")])
        factory.start_ok = True
        farm.cycle(at(1), [listed("Jevv", "http://bridge.test/2/camera.m3u8")])

        new = factory.made[1]
        assert new.starts == [at(1)]
        assert new.is_running()

    def test_a_given_up_person_with_a_new_address_is_treated_as_new(self):
        farm, factory, _free = build_farm(start_ok=False)

        farm.cycle(at(0), [listed("Jevv", "http://bridge.test/1/camera.m3u8")])
        farm.cycle(at(5), [listed("Jevv", "http://bridge.test/1/camera.m3u8")])
        factory.start_ok = True
        farm.cycle(at(10), [listed("Jevv", "http://bridge.test/2/camera.m3u8")])

        new = factory.made[1]
        assert new.starts == [at(10)]
        assert new.is_running()


# ---------------------------------------------------------------------------
# Given Up
# ---------------------------------------------------------------------------

class TestGivenUp:
    """An exhausted Retry Limit is quiet while the person stays listed."""

    def _give_up(self, farm, factory):
        """Drive one person to Given Up through two failed first starts."""
        farm.cycle(at(0), [listed("Jevv")])
        farm.cycle(at(5), [listed("Jevv")])
        return factory.made[0]

    def test_the_retry_limit_gives_up_with_one_warning(self, caplog):
        caplog.set_level(logging.DEBUG)
        farm, factory, _free = build_farm(start_ok=False)

        engine = self._give_up(farm, factory)

        assert engine.starts == [at(0), at(5)]
        give_up = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING
            and "giving up while they stay on the Stream List" in record.getMessage()
        ]
        assert len(give_up) == 1
        assert "Jevv" in give_up[0]

    def test_a_given_up_person_gets_no_further_attempts_while_listed(self, caplog):
        caplog.set_level(logging.DEBUG)
        farm, factory, _free = build_farm(start_ok=False)
        engine = self._give_up(farm, factory)
        caplog.clear()

        farm.cycle(at(20), [listed("Jevv")])
        farm.cycle(at(25), [listed("Jevv")])

        assert engine.starts == [at(0), at(5)]
        assert engine.supervisions == [at(0), at(5)]
        assert messages(caplog) == []

    def test_a_given_up_person_leaving_and_returning_starts_again(self):
        farm, factory, _free = build_farm(start_ok=False)
        self._give_up(farm, factory)

        farm.cycle(at(10), [])
        farm.cycle(at(15), [])
        factory.start_ok = True
        farm.cycle(at(20), [listed("Jevv")])

        assert len(factory.made) == 2
        assert factory.made[1].starts == [at(20)]
        assert factory.made[1].is_running()

    def test_the_engine_giving_up_marks_the_person_without_extra_noise(self, caplog):
        caplog.set_level(logging.DEBUG)
        farm, factory, _free = build_farm()
        farm.cycle(at(0), [listed("Jevv")])
        engine = factory.made[0]

        # The engine reconnected twice and reported gave-up; its own line was
        # written in the engine, so the farm only notes it at debug.
        engine.running = False
        engine.idle_status = STATUS_GAVE_UP
        caplog.clear()
        farm.cycle(at(5), [listed("Jevv")])

        assert engine.supervisions == [at(0), at(5)]
        assert not any(
            record.levelno >= logging.INFO and "Jevv" in record.getMessage()
            for record in caplog.records
        )

        caplog.clear()
        farm.cycle(at(10), [listed("Jevv")])
        assert engine.supervisions == [at(0), at(5)]
        assert messages(caplog) == []


# ---------------------------------------------------------------------------
# A first start that failed is the farm's own retry
# ---------------------------------------------------------------------------

class TestFirstStartRetries:
    """Nothing was ever started, so the engine cannot reconnect it."""

    def test_a_failed_first_start_is_retried_after_the_wait(self, caplog):
        caplog.set_level(logging.DEBUG)
        farm, factory, _free = build_farm(start_ok=False)
        farm.cycle(at(0), [listed("Jevv")])
        engine = factory.made[0]

        assert engine.starts == [at(0)]
        assert any(
            record.levelno == logging.WARNING and "Jevv" in record.getMessage()
            for record in caplog.records
        )

        # Not yet: the reconnect wait is five seconds.
        farm.cycle(at(4), [listed("Jevv")])
        assert engine.starts == [at(0)]

        engine.start_ok = True
        farm.cycle(at(5), [listed("Jevv")])
        assert engine.starts == [at(0), at(5)]
        assert engine.is_running()

    def test_a_recorder_waiting_to_reconnect_is_left_to_the_engine(self):
        farm, factory, _free = build_farm()
        farm.cycle(at(0), [listed("Jevv")])
        engine = factory.made[0]

        # The child dropped; the engine is waiting out its own reconnect delay.
        engine.running = False
        engine.idle_status = STATUS_WAITING
        farm.cycle(at(5), [listed("Jevv")])

        assert engine.starts == [at(0)]
        assert engine.supervisions == [at(0), at(5)]

    def test_a_first_start_that_never_works_costs_only_the_limit(self):
        farm, factory, _free = build_farm(start_ok=False)
        farm.cycle(at(0), [listed("Jevv")])
        engine = factory.made[0]

        for moment in (5, 10, 15, 20):
            farm.cycle(at(moment), [listed("Jevv")])

        # Two attempts only: the limit is two, and Given Up holds after that.
        assert engine.starts == [at(0), at(5)]


# ---------------------------------------------------------------------------
# A Schedule edited while a Recording Day is in progress
# ---------------------------------------------------------------------------

class MutableDayRule:
    """A Recording Day rule whose answer a test can change, like an edit.

    The real reader re-reads the Schedule file every few seconds and hands the
    recorder only the answer. Changing ``day`` here stands for an edit that the
    reader has already picked up.
    """

    def __init__(self, day):
        self.day = day
        self.asked = []

    def __call__(self, moment):
        self.asked.append(moment)
        return self.day


class TestScheduleEditMidDay:
    """The farm never moves a session; only a new start may change the day."""

    def test_the_rule_changing_mid_day_stops_and_starts_nobody(self):
        # The day rule is re-read constantly, so its answer changes mid-run.
        # The farm must not react: the latch lives with the recorder.
        rule = MutableDayRule(datetime.date(2024, 1, 1))
        factory = FakeRecorderFactory()
        farm = ListRecorderFarm(
            make_settings(),
            recorder_factory=factory,
            free_space_bytes=FakeFreeSpace(),
            recording_day_rule=rule,
            claim_book=FakeClaimBook(),
        )
        farm.cycle(at(0), [listed("Jevv")])
        engine = factory.made[0]

        rule.day = datetime.date(2024, 1, 2)
        farm.cycle(at(5), [listed("Jevv")])
        farm.cycle(at(10), [listed("Jevv")])

        assert engine.stops == 0
        assert engine.starts == [at(0)]
        assert engine.is_running()
        assert len(factory.made) == 1

    def test_the_engines_keep_one_day_rule_and_the_reader_owns_the_edits(self):
        # The engine is handed the rule once, at its start; the reader is free
        # to replace what that rule answers without the engine being rebuilt.
        rule = MutableDayRule(datetime.date(2024, 1, 1))
        factory = FakeRecorderFactory()
        farm = ListRecorderFarm(
            make_settings(),
            recorder_factory=factory,
            free_space_bytes=FakeFreeSpace(),
            recording_day_rule=rule,
            claim_book=FakeClaimBook(),
        )

        farm.cycle(at(0), [listed("Jevv")])
        first_settings = factory.made[0].settings

        rule.day = datetime.date(2024, 1, 2)
        farm.cycle(at(5), [listed("Jevv")])

        assert first_settings.recording_day_rule is rule
        assert factory.made[0].settings is first_settings

    def test_a_person_returning_after_an_edit_starts_with_the_new_answer(self):
        # Nothing is stopped by the edit, but a person who leaves and returns
        # gets a new engine and therefore the newest answer.
        rule = MutableDayRule(datetime.date(2024, 1, 1))
        factory = FakeRecorderFactory()
        farm = ListRecorderFarm(
            make_settings(),
            recorder_factory=factory,
            free_space_bytes=FakeFreeSpace(),
            recording_day_rule=rule,
            claim_book=FakeClaimBook(),
        )
        farm.cycle(at(0), [listed("Jevv")])
        rule.day = datetime.date(2024, 1, 2)
        farm.cycle(at(5), [])
        farm.cycle(at(10), [])

        farm.cycle(at(15), [listed("Jevv")])

        assert len(factory.made) == 2
        assert factory.made[1].settings.recording_day_rule is rule
        assert factory.made[1].settings.recording_day_rule(at(15)) == datetime.date(
            2024, 1, 2
        )


# ---------------------------------------------------------------------------
# A reply that cannot be read
# ---------------------------------------------------------------------------

class TestUnreadableReply:
    """An unreadable reply stops nothing and forgets nobody."""

    def test_none_stops_nothing_and_forgets_nobody(self, caplog):
        caplog.set_level(logging.DEBUG)
        farm, factory, _free = build_farm()
        farm.cycle(at(0), [listed("Jevv")])
        engine = factory.made[0]

        farm.cycle(at(5), None)

        assert engine.stops == 0
        assert engine.is_running()
        assert len(factory.made) == 1
        assert engine.supervisions == [at(0), at(5)]

    def test_none_on_the_first_reply_is_harmless(self):
        farm, factory, _free = build_farm()

        farm.cycle(at(0), None)

        assert factory.made == []

    def test_none_does_not_count_as_a_missed_reply(self):
        farm, factory, _free = build_farm()
        farm.cycle(at(0), [listed("Jevv")])
        engine = factory.made[0]

        farm.cycle(at(5), None)
        farm.cycle(at(10), [])

        # The miss counter saw only the second reply, so the person stays.
        assert engine.stops == 0
        assert engine.is_running()

    def test_warning_once_then_debug_then_information_on_recovery(self, caplog):
        caplog.set_level(logging.DEBUG)
        farm, _factory, _free = build_farm()

        farm.cycle(at(0), None)
        farm.cycle(at(5), None)
        farm.cycle(at(10), [], )
        farm.cycle(at(15), [])

        warnings = [
            record for record in caplog.records if record.levelno == logging.WARNING
        ]
        assert len(warnings) == 1
        assert "could not be read" in warnings[0].getMessage()

        debug_repeats = [
            record
            for record in caplog.records
            if record.levelno == logging.DEBUG
            and "could not be read" in record.getMessage()
        ]
        assert len(debug_repeats) == 1

        recovered = [
            record
            for record in caplog.records
            if record.levelno == logging.INFO
            and "answering again" in record.getMessage()
        ]
        assert len(recovered) == 1

    def test_a_long_outage_warns_again_every_tenth_reply(self, caplog):
        # The PRD's failure table asks for one warning per ten consecutive
        # unreadable replies, so an outage lasting minutes is still visible.
        caplog.set_level(logging.WARNING)
        farm, _factory, _free = build_farm()

        for number in range(10):
            farm.cycle(at(number * 5), None)

        warnings = [
            record
            for record in caplog.records
            if record.levelno == logging.WARNING
            and "could not be read" in record.getMessage()
        ]
        assert len(warnings) == 2
        assert "10 times in a row" in warnings[1].getMessage()


# ---------------------------------------------------------------------------
# The disk guard
# ---------------------------------------------------------------------------

class TestDiskGuard:
    """Low space warns once; critically low space stops everything once."""

    def test_entering_the_stop_level_stops_everything_through_stop_for_disk(
        self, caplog
    ):
        caplog.set_level(logging.DEBUG)
        farm, factory, free = build_farm()
        farm.cycle(at(0), [listed("Jevv"), listed("noww")])
        first, second = factory.made

        free.gigabytes = 1.0
        farm.cycle(at(5), [listed("Jevv"), listed("noww")])

        assert first.disk_stops == 1
        assert second.disk_stops == 1
        assert first.stops == 0
        assert second.stops == 0
        assert any(
            record.levelno == logging.ERROR
            and "critically low" in record.getMessage()
            for record in caplog.records
        )

    def test_the_latch_stops_everything_once_and_keeps_the_people(self, caplog):
        caplog.set_level(logging.DEBUG)
        farm, factory, free = build_farm()
        farm.cycle(at(0), [listed("Jevv")])
        engine = factory.made[0]

        free.gigabytes = 1.0
        farm.cycle(at(5), [listed("Jevv")])
        caplog.clear()
        farm.cycle(at(10), [listed("Jevv")])
        farm.cycle(at(15), [listed("Jevv")])

        assert engine.disk_stops == 1
        assert messages(caplog) == []

    def test_the_latch_blocks_new_starts(self):
        farm, factory, free = build_farm()
        farm.cycle(at(0), [listed("Jevv")])
        free.gigabytes = 1.0
        farm.cycle(at(5), [listed("Jevv")])

        farm.cycle(at(10), [listed("Jevv"), listed("noww")])

        assert len(factory.made) == 1

    def test_space_back_at_the_warning_level_resumes_everyone(self, caplog):
        caplog.set_level(logging.DEBUG)
        farm, factory, free = build_farm()
        farm.cycle(at(0), [listed("Jevv"), listed("noww")])
        free.gigabytes = 1.0
        farm.cycle(at(5), [listed("Jevv"), listed("noww")])

        free.gigabytes = 50.0
        farm.cycle(at(10), [listed("Jevv"), listed("noww")])

        for engine in factory.made:
            assert engine.starts == [at(0), at(10)]
            assert engine.is_running()
        assert any(
            record.levelno == logging.INFO
            and "resuming List Recordings" in record.getMessage()
            for record in caplog.records
        )

    def test_recovery_gives_a_given_up_person_a_fresh_run(self):
        farm, factory, free = build_farm(start_ok=False)
        farm.cycle(at(0), [listed("Jevv")])
        farm.cycle(at(5), [listed("Jevv")])
        engine = factory.made[0]

        free.gigabytes = 1.0
        farm.cycle(at(10), [listed("Jevv")])

        free.gigabytes = 50.0
        engine.start_ok = True
        farm.cycle(at(15), [listed("Jevv")])

        assert engine.starts == [at(0), at(5), at(15)]
        assert engine.is_running()

    def test_the_low_space_warning_is_one_per_crossing(self, caplog):
        caplog.set_level(logging.DEBUG)
        farm, _factory, free = build_farm()

        free.gigabytes = 5.0
        farm.cycle(at(0), [])
        farm.cycle(at(5), [])
        low_space = [
            record
            for record in caplog.records
            if record.levelno == logging.WARNING
            and "Low disk space" in record.getMessage()
        ]
        assert len(low_space) == 1

        free.gigabytes = 50.0
        farm.cycle(at(10), [])
        free.gigabytes = 5.0
        farm.cycle(at(15), [])

        low_space = [
            record
            for record in caplog.records
            if record.levelno == logging.WARNING
            and "Low disk space" in record.getMessage()
        ]
        assert len(low_space) == 2

    def test_a_recording_keeps_running_at_the_warning_level(self):
        farm, factory, free = build_farm()
        free.gigabytes = 5.0

        farm.cycle(at(0), [listed("Jevv")])
        farm.cycle(at(5), [listed("Jevv")])

        engine = factory.made[0]
        assert engine.starts == [at(0)]
        assert engine.is_running()

    def test_ignoring_disk_constraints_skips_the_guard_and_keeps_recording(self):
        farm, factory, free = build_farm(
            settings=make_settings(ignore_disk_constraints=True)
        )
        free.gigabytes = 0.0

        farm.cycle(at(0), [listed("Jevv")])
        farm.cycle(at(5), [listed("Jevv"), listed("noww")])

        assert free.reads == 0
        assert len(factory.made) == 2
        assert all(engine.disk_stops == 0 for engine in factory.made)
        assert all(engine.is_running() for engine in factory.made)


# ---------------------------------------------------------------------------
# One fault never ends the program
# ---------------------------------------------------------------------------

class TestFaults:
    """A broken boundary is logged and the next cycle carries on."""

    def test_a_broken_free_space_read_never_ends_the_cycle(self, caplog):
        caplog.set_level(logging.ERROR)
        reads = []

        def flaky_free_space(folder):
            reads.append(folder)
            if len(reads) == 1:
                raise OSError("the disk could not be read")
            return 50 * GB

        factory = FakeRecorderFactory()
        farm = ListRecorderFarm(
            make_settings(),
            recorder_factory=factory,
            free_space_bytes=flaky_free_space,
            claim_book=FakeClaimBook(),
        )

        farm.cycle(at(0), [listed("Jevv")])
        assert factory.made == []
        assert any(
            record.levelno == logging.ERROR for record in caplog.records
        )

        farm.cycle(at(5), [listed("Jevv")])
        assert len(factory.made) == 1
        assert factory.made[0].is_running()

    def test_a_start_that_throws_does_not_disturb_another_person(self, caplog):
        caplog.set_level(logging.ERROR)

        class ExplodingRecorder(FakeRecorder):
            def start(self, moment):
                self.starts.append(moment)
                raise RuntimeError("the engine broke")

        class OneBrokenFactory(FakeRecorderFactory):
            def __call__(self, settings):
                engine_type = (
                    ExplodingRecorder
                    if settings.clip_name_prefix == "Jevv_"
                    else FakeRecorder
                )
                engine = engine_type(settings)
                self.made.append(engine)
                return engine

        factory = OneBrokenFactory()
        farm = ListRecorderFarm(
            make_settings(),
            recorder_factory=factory,
            free_space_bytes=FakeFreeSpace(),
            claim_book=FakeClaimBook(),
        )

        farm.cycle(at(0), [listed("Jevv"), listed("noww")])

        broken, healthy = factory.made
        assert broken.starts == [at(0)]
        assert healthy.starts == [at(0)]
        assert healthy.is_running()
        assert any(
            record.levelno == logging.ERROR and "Jevv" in record.getMessage()
            for record in caplog.records
        )


# ---------------------------------------------------------------------------
# Stopping everything
# ---------------------------------------------------------------------------

class TestStopAll:
    """No child survives the program."""

    def test_stop_all_stops_every_child(self):
        farm, factory, _free = build_farm()
        farm.cycle(at(0), [listed("Jevv"), listed("noww")])

        farm.stop_all()

        assert [engine.stops for engine in factory.made] == [1, 1]
        assert not any(engine.is_running() for engine in factory.made)

    def test_stop_all_keeps_going_when_one_child_throws(self, caplog):
        caplog.set_level(logging.DEBUG)
        farm, factory, _free = build_farm()
        farm.cycle(at(0), [listed("Jevv"), listed("noww")])
        broken, healthy = factory.made

        def explode():
            raise RuntimeError("boom")

        broken.stop = explode
        farm.stop_all()

        assert broken.stops == 0
        assert healthy.stops == 1
        assert any(
            record.levelno == logging.ERROR and "Jevv" in record.getMessage()
            for record in caplog.records
        )


# ---------------------------------------------------------------------------
# The running count line
# ---------------------------------------------------------------------------

class TestRunningCount:
    """One information line, and only when the number changes."""

    def test_the_count_line_appears_only_when_the_count_changes(self, caplog):
        caplog.set_level(logging.DEBUG)
        farm, _factory, _free = build_farm()

        farm.cycle(at(0), [listed("Jevv")])
        farm.cycle(at(5), [listed("Jevv")])
        farm.cycle(at(10), [listed("Jevv"), listed("noww")])
        farm.cycle(at(15), [listed("Jevv"), listed("noww")])
        farm.cycle(at(20), [])
        farm.cycle(at(25), [])

        assert count_lines(caplog) == [
            "One person is recording.",
            "2 people are recording.",
            "No List Recordings are running now.",
        ]


# ---------------------------------------------------------------------------
# Reading a reply
# ---------------------------------------------------------------------------

class TestReadingTheReply:
    """The list client is faked; only the reading rules are exercised."""

    def test_the_request_timeout_follows_the_poll_interval(self):
        assert record_streams.list_request_timeout(5.0) == 5.0
        assert record_streams.list_request_timeout(30.0) == 10.0
        assert record_streams.list_request_timeout(0.2) == 1.0

    def test_a_good_reply_gives_its_people(self, monkeypatch):
        seen = []

        def fetch(address, timeout):
            seen.append((address, timeout))
            return (
                '[{"username": "Jevv", '
                '"stream": "http://bridge.test/1/camera.m3u8"}]'
            )

        monkeypatch.setattr(record_streams, "fetch_stream_list_text", fetch)

        entries = record_streams.read_list_entries("http://bridge.test/", 5.0)

        assert entries == [listed("Jevv")]
        assert seen == [("http://bridge.test/", 5.0)]

    def test_an_empty_array_is_a_readable_empty_list(self, monkeypatch):
        monkeypatch.setattr(
            record_streams, "fetch_stream_list_text", lambda address, timeout: "[]"
        )

        assert record_streams.read_list_entries("http://bridge.test/", 5.0) == []

    def test_a_non_array_reply_is_unreadable(self, monkeypatch):
        monkeypatch.setattr(
            record_streams,
            "fetch_stream_list_text",
            lambda address, timeout: '{"username": "Jevv"}',
        )

        assert record_streams.read_list_entries("http://bridge.test/", 5.0) is None

    def test_text_that_is_not_json_is_unreadable(self, monkeypatch):
        monkeypatch.setattr(
            record_streams,
            "fetch_stream_list_text",
            lambda address, timeout: "<html>Not Found</html>",
        )

        assert record_streams.read_list_entries("http://bridge.test/", 5.0) is None

    def test_a_failed_request_is_an_unreadable_reply(self, monkeypatch, caplog):
        # A refused connection or a timeout proves nothing about who is
        # streaming, so it must reach the cycle the same way a malformed reply
        # does: as None, so nothing is stopped and the warning is written once
        # rather than one error line per poll.
        caplog.set_level(logging.DEBUG)

        def fetch(address, timeout):
            raise OSError("connection refused")

        monkeypatch.setattr(record_streams, "fetch_stream_list_text", fetch)

        assert record_streams.read_list_entries("http://bridge.test/", 5.0) is None
        assert any(
            "connection refused" in record.getMessage() for record in caplog.records
        )

    def test_one_successful_fetch_is_json_decoded_once(self, monkeypatch):
        calls = []
        real_loads = stream_list.json.loads

        def counting_loads(text):
            calls.append(text)
            return real_loads(text)

        monkeypatch.setattr(stream_list.json, "loads", counting_loads)
        reply = (
            '[{"username": "Jevv", '
            '"stream": "http://bridge.test/1/camera.m3u8"}]'
        )
        monkeypatch.setattr(
            record_streams, "fetch_stream_list_text", lambda address, timeout: reply
        )

        assert record_streams.read_list_entries("http://bridge.test/", 5.0) == [
            listed("Jevv")
        ]
        assert calls == [reply]

    def test_a_malformed_tail_after_entries_is_unreadable_and_decoded_once(
        self, monkeypatch, caplog
    ):
        caplog.set_level(logging.DEBUG)
        calls = []
        real_loads = stream_list.json.loads

        def counting_loads(text):
            calls.append(text)
            return real_loads(text)

        monkeypatch.setattr(stream_list.json, "loads", counting_loads)
        reply = (
            '[{"username": "Jevv", '
            '"stream": "http://bridge.test/1/camera.m3u8"},'
        )
        monkeypatch.setattr(
            record_streams, "fetch_stream_list_text", lambda address, timeout: reply
        )

        assert record_streams.read_list_entries("http://bridge.test/", 5.0) is None
        assert calls == [reply]
        assert any(
            "not a JSON array" in record.getMessage() for record in caplog.records
        )

    def test_a_valid_array_of_all_skipped_items_is_an_empty_roster(
        self, monkeypatch, caplog
    ):
        caplog.set_level(logging.DEBUG)
        reply = '[{"username": "Qiqi"}, {"username": "noww"}]'
        monkeypatch.setattr(
            record_streams, "fetch_stream_list_text", lambda address, timeout: reply
        )

        assert record_streams.read_list_entries("http://bridge.test/", 5.0) == []
        assert sum(
            "Stream List item" in record.getMessage()
            and record.levelno == logging.DEBUG
            for record in caplog.records
        ) == 2


# ---------------------------------------------------------------------------
# A reply read by the poll, then reconciled for real
# ---------------------------------------------------------------------------

JEVV_REPLY = (
    '[{"username": "Jevv", "stream": "http://bridge.test/1/camera.m3u8"}]'
)


def feed_poll(monkeypatch, farm, moment, reply):
    """Fetch *reply* through the real reader, then reconcile the result."""
    if isinstance(reply, BaseException):
        def fetch(address, timeout):
            raise reply
    else:
        def fetch(address, timeout):
            return reply

    monkeypatch.setattr(record_streams, "fetch_stream_list_text", fetch)
    entries = record_streams.read_list_entries("http://bridge.test/", 5.0)
    farm.cycle(moment, entries)
    return entries


class TestPollThroughReconciliation:
    """The real list reader feeds the real reconciliation rules."""

    def test_exact_duplicate_is_dropped_and_case_variants_keep_their_order(
        self, monkeypatch, caplog
    ):
        caplog.set_level(logging.DEBUG)
        farm, factory, _free = build_farm()
        reply = json.dumps(
            [
                {"username": "Qiqi", "stream": "http://bridge.test/first.m3u8"},
                {"username": "qiqi", "stream": "http://bridge.test/second.m3u8"},
                {"username": "broken"},
                {"username": "Qiqi", "stream": "http://bridge.test/repeat.m3u8"},
                {"username": "noww", "stream": "http://bridge.test/third.m3u8"},
            ]
        )

        feed_poll(monkeypatch, farm, at(0), reply)

        assert [engine.settings.person_name for engine in factory.made] == [
            "Qiqi",
            "qiqi",
            "noww",
        ]
        assert [engine.settings.stream_url for engine in factory.made] == [
            "http://bridge.test/first.m3u8",
            "http://bridge.test/second.m3u8",
            "http://bridge.test/third.m3u8",
        ]
        assert all(engine.starts == [at(0)] for engine in factory.made)
        assert any(
            record.levelno == logging.DEBUG
            and "item 4" in record.getMessage()
            and "already listed" in record.getMessage()
            for record in caplog.records
        )
        assert any(
            record.levelno == logging.DEBUG
            and "item 3" in record.getMessage()
            and "no stream" in record.getMessage()
            for record in caplog.records
        )
        assert not any(
            "Duplicate Stream List entry" in record.getMessage()
            for record in caplog.records
        )

    @pytest.mark.parametrize(
        "bad_reply",
        [
            '[{"username": "Jevv", "stream": "http://bridge.test/1/camera.m3u8"},',
            '{"username": "Jevv", "stream": "http://bridge.test/1/camera.m3u8"}',
            "<html>Not Found</html>",
            OSError("connection refused"),
        ],
        ids=["malformed-tail", "non-array", "not-json", "transport-failed"],
    )
    def test_bad_replies_give_no_absence_evidence(
        self, monkeypatch, bad_reply
    ):
        farm, factory, _free = build_farm()
        feed_poll(monkeypatch, farm, at(0), JEVV_REPLY)
        engine = factory.made[0]

        feed_poll(monkeypatch, farm, at(5), bad_reply)

        assert engine.stops == 0
        assert engine.is_running()

        # Only the first valid empty reply is one miss; the bad reply before it
        # neither advanced the Absence Grace nor caused a stop.
        feed_poll(monkeypatch, farm, at(10), "[]")
        assert engine.stops == 0
        assert engine.is_running()

        feed_poll(monkeypatch, farm, at(15), "[]")
        assert engine.stops == 1
        assert not engine.is_running()

    def test_bad_reply_warning_repeat_and_recovery_match_existing_logs(
        self, monkeypatch, caplog
    ):
        caplog.set_level(logging.DEBUG)
        farm, factory, _free = build_farm()
        feed_poll(monkeypatch, farm, at(0), JEVV_REPLY)
        bad_reply = (
            '[{"username": "Jevv", "stream": "http://bridge.test/1/camera.m3u8"},'
        )

        feed_poll(monkeypatch, farm, at(5), bad_reply)
        feed_poll(monkeypatch, farm, at(10), bad_reply)
        caplog.clear()
        feed_poll(monkeypatch, farm, at(15), JEVV_REPLY)

        caplog.clear()
        feed_poll(monkeypatch, farm, at(20), bad_reply)
        feed_poll(monkeypatch, farm, at(25), bad_reply)
        feed_poll(monkeypatch, farm, at(30), JEVV_REPLY)

        warnings = [
            record
            for record in caplog.records
            if record.levelno == logging.WARNING
            and "could not be read" in record.getMessage()
        ]
        assert len(warnings) == 1
        debug_repeats = [
            record
            for record in caplog.records
            if record.levelno == logging.DEBUG
            and "could not be read" in record.getMessage()
        ]
        assert len(debug_repeats) == 1
        assert "2 times in a row" in debug_repeats[0].getMessage()
        recovered = [
            record
            for record in caplog.records
            if record.levelno == logging.INFO
            and "answering again" in record.getMessage()
        ]
        assert len(recovered) == 1

    def test_valid_empty_and_all_skipped_replies_keep_absence_grace_effect(
        self, monkeypatch, caplog
    ):
        caplog.set_level(logging.DEBUG)
        farm, factory, _free = build_farm()
        feed_poll(monkeypatch, farm, at(0), JEVV_REPLY)
        engine = factory.made[0]

        feed_poll(monkeypatch, farm, at(5), "[]")
        assert engine.stops == 0
        assert engine.is_running()

        # A valid array whose only item is skipped still reconciles as an empty
        # roster, so this is the second miss and Jevv stops.
        feed_poll(monkeypatch, farm, at(10), '[{"username": "Qiqi"}]')

        assert engine.stops == 1
        assert not engine.is_running()
        assert any(
            "missing from the Stream List once" in text
            for text in messages(caplog)
        )
        assert any("left the Stream List" in text for text in messages(caplog))
        assert any(
            record.levelno == logging.DEBUG
            and "item 1" in record.getMessage()
            and "no stream" in record.getMessage()
            for record in caplog.records
        )

    def test_a_valid_reply_between_misses_forgets_the_miss(
        self, monkeypatch
    ):
        farm, factory, _free = build_farm()
        feed_poll(monkeypatch, farm, at(0), JEVV_REPLY)
        engine = factory.made[0]

        feed_poll(monkeypatch, farm, at(5), "[]")
        feed_poll(monkeypatch, farm, at(10), JEVV_REPLY)
        feed_poll(monkeypatch, farm, at(15), "[]")

        assert engine.stops == 0
        assert engine.is_running()

        feed_poll(monkeypatch, farm, at(20), "[]")
        assert engine.stops == 1

    def test_large_valid_arrays_keep_full_recording_coverage(
        self, monkeypatch
    ):
        farm, factory, _free = build_farm()
        people = [
            {
                "username": "Person%04d" % number,
                "stream": "http://bridge.test/%d/camera.m3u8" % number,
            }
            for number in range(1000)
        ]

        entries = feed_poll(monkeypatch, farm, at(0), json.dumps(people))

        assert len(entries) == 1000
        assert len(factory.made) == 1000
        assert [engine.settings.person_name for engine in factory.made] == [
            "Person%04d" % number for number in range(1000)
        ]
        assert [engine.settings.stream_url for engine in factory.made] == [
            "http://bridge.test/%d/camera.m3u8" % number
            for number in range(1000)
        ]
        assert all(engine.starts == [at(0)] for engine in factory.made)

    def test_folder_identity_and_address_change_match_existing_behavior(
        self, monkeypatch, caplog
    ):
        caplog.set_level(logging.DEBUG)
        farm, factory, _free = build_farm()
        feed_poll(
            monkeypatch,
            farm,
            at(0),
            '[{"username": "Alif Naim", '
            '"stream": "http://bridge.test/1/camera.m3u8"}]',
        )
        first = factory.made[0]
        first_folder = recorder.clip_folder_for(
            first.settings, at(0).date()
        )
        assert first_folder == r"D:\Clips\20240101\Alif_Naim"
        assert first.settings.clip_name_prefix == "Alif_Naim_"

        # Same exact username, changed address: same folder identity, old
        # child closed, fresh child on the new address.
        feed_poll(
            monkeypatch,
            farm,
            at(5),
            '[{"username": "Alif Naim", '
            '"stream": "http://bridge.test/2/camera.m3u8"}]',
        )
        second = factory.made[1]
        second_folder = recorder.clip_folder_for(
            second.settings, at(0).date()
        )

        assert first.stops == 1
        assert not first.is_running()
        assert second.starts == [at(5)]
        assert second.settings.person_name == "Alif_Naim"
        assert second.settings.clip_name_prefix == "Alif_Naim_"
        assert second.settings.stream_url == "http://bridge.test/2/camera.m3u8"
        assert second_folder == first_folder
        assert any(
            "stream address for Alif_Naim changed" in text
            for text in messages(caplog)
        )

    def test_a_case_variant_is_a_separate_person_and_does_not_take_over(
        self, monkeypatch, caplog
    ):
        caplog.set_level(logging.DEBUG)
        farm, factory, _free = build_farm()
        feed_poll(
            monkeypatch,
            farm,
            at(0),
            '[{"username": "Alif Naim", '
            '"stream": "http://bridge.test/1/camera.m3u8"}]',
        )
        first = factory.made[0]

        feed_poll(
            monkeypatch,
            farm,
            at(5),
            '[{"username": "Alif Naim", "stream": "http://bridge.test/1/camera.m3u8"},'
            ' {"username": "alif naim", "stream": "http://bridge.test/2/camera.m3u8"}]',
        )

        second = factory.made[1]
        assert first.stops == 0
        assert first.is_running()
        assert first.settings.stream_url == "http://bridge.test/1/camera.m3u8"
        assert second.starts == [at(5)]
        assert second.settings.person_name == "alif_naim"
        assert second.settings.clip_name_prefix == "alif_naim_"
        assert second.settings.stream_username == "alif naim"
        assert second.settings.stream_url == "http://bridge.test/2/camera.m3u8"


# ---------------------------------------------------------------------------
# Exact username identity, claims and holds in the farm
# ---------------------------------------------------------------------------

class TestExactUsernameFarm:
    def test_a_hand_built_exact_repeat_keeps_the_first_entry_only(self):
        farm, factory, _free = build_farm()
        first = listed("Qiqi", "http://bridge.test/first.m3u8")
        repeat = listed("Qiqi", "http://bridge.test/second.m3u8")

        farm.cycle(at(0), [first, repeat])

        assert len(factory.made) == 1
        assert factory.made[0].settings.stream_url == "http://bridge.test/first.m3u8"
        assert factory.made[0].settings.stream_username == "Qiqi"

    def test_case_variants_have_independent_absence_grace(self):
        farm, factory, _free = build_farm()
        farm.cycle(
            at(0), [listed("Qiqi", "http://bridge.test/1.m3u8"), listed("qiqi", "http://bridge.test/1.m3u8")]
        )
        upper, lower = factory.made

        # Only qiqi misses two replies; Qiqi stays listed and keeps recording.
        farm.cycle(at(5), [listed("Qiqi", "http://bridge.test/1.m3u8")])
        assert upper.stops == 0
        assert lower.stops == 0
        farm.cycle(at(10), [listed("Qiqi", "http://bridge.test/1.m3u8")])
        assert upper.stops == 0
        assert upper.is_running()
        assert lower.stops == 1
        assert not lower.is_running()

        # qiqi returns as a fresh recorder under its own spelling.
        farm.cycle(at(15), [listed("Qiqi", "http://bridge.test/1.m3u8"), listed("qiqi", "http://bridge.test/1.m3u8")])
        assert len(factory.made) == 3
        assert factory.made[2].settings.person_name == "qiqi"
        assert factory.made[2].settings.stream_username == "qiqi"
        assert upper.stops == 0

    def test_an_address_change_for_one_case_variant_leaves_the_other_alone(self):
        farm, factory, _free = build_farm()
        farm.cycle(
            at(0), [listed("Qiqi", "http://bridge.test/1.m3u8"), listed("qiqi", "http://bridge.test/1.m3u8")]
        )
        upper, lower = factory.made

        farm.cycle(
            at(5),
            [listed("Qiqi", "http://bridge.test/1.m3u8"), listed("qiqi", "http://bridge.test/2.m3u8")],
        )

        assert upper.stops == 0
        assert upper.is_running()
        assert lower.stops == 1
        replaced = factory.made[2]
        assert replaced.settings.stream_username == "qiqi"
        assert replaced.settings.person_name == "qiqi"
        assert replaced.settings.stream_url == "http://bridge.test/2.m3u8"

    def test_case_variants_have_independent_retry_budgets(self):
        class SelectiveFactory(FakeRecorderFactory):
            def __call__(self, settings):
                engine = FakeRecorder(settings, start_ok=False)
                engine.start_ok = settings.stream_username == "qiqi"
                self.made.append(engine)
                return engine

        factory = SelectiveFactory()
        farm = ListRecorderFarm(
            make_settings(),
            recorder_factory=factory,
            free_space_bytes=FakeFreeSpace(),
            claim_book=FakeClaimBook(),
        )
        farm.cycle(
            at(0), [listed("Qiqi", "http://bridge.test/1.m3u8"), listed("qiqi", "http://bridge.test/1.m3u8")]
        )
        bad, good = factory.made
        farm.cycle(at(5), [listed("Qiqi", "http://bridge.test/1.m3u8"), listed("qiqi", "http://bridge.test/1.m3u8")])

        assert bad.starts == [at(0), at(5)]
        assert good.starts == [at(0)]
        assert good.is_running()
        assert not bad.is_running()

    def test_an_existing_claim_name_is_reused_after_a_return(self):
        claim_book = FakeClaimBook()
        existing = claim_book.prepare(
            at(0).date(), "a b", "a_b_2"
        ).claim
        farm, factory, _free = build_farm(claim_book=claim_book)

        farm.cycle(at(0), [listed("a b")])

        assert factory.made[0].settings.person_name == "a_b_2"
        assert factory.made[0].settings.clip_name_prefix == "a_b_2_"
        assert claim_book.lookup(at(0).date(), "a b").claim is existing

    def test_a_same_day_claim_keeps_a_departed_name_from_a_new_person(self):
        claim_book = FakeClaimBook()
        claim_book.prepare(at(0).date(), "a b", "a_b")
        farm, factory, _free = build_farm(claim_book=claim_book)

        farm.cycle(at(20), [listed("a_b")])

        assert factory.made[0].settings.person_name == "a_b_2"
        assert claim_book.prepare(at(0).date(), "a_b", "a_b_2").ok

    def test_a_held_person_does_not_stop_unrelated_recordings(self, caplog):
        caplog.set_level(logging.DEBUG)
        claim_book = FakeClaimBook()
        claim_book.reject["Blocked"] = "The folder 'D:\\Clips\\20240101\\Blocked' is held."
        farm, factory, _free = build_farm(claim_book=claim_book)

        farm.cycle(at(0), [listed("Blocked"), listed("Healthy")])

        assert len(factory.made) == 1
        assert factory.made[0].settings.stream_username == "Healthy"
        assert factory.made[0].is_running()
        assert any(
            "The folder 'D:\\Clips\\20240101\\Blocked' is held." in text
            for text in messages(caplog)
        )

        # While still held no repeated log noise; when the path clears the
        # person starts without restarting the other person.
        caplog.clear()
        farm.cycle(at(5), [listed("Blocked"), listed("Healthy")])
        assert len(factory.made) == 1
        assert messages(caplog) == []

        del claim_book.reject["Blocked"]
        farm.cycle(at(10), [listed("Blocked"), listed("Healthy")])
        assert len(factory.made) == 2
        assert factory.made[1].settings.stream_username == "Blocked"
        assert factory.made[1].is_running()
        assert factory.made[0].stops == 0

    def test_prepare_uses_the_exact_username_and_the_day_rule(self):
        rule = MutableDayRule(datetime.date(2024, 1, 2))
        claim_book = FakeClaimBook()
        factory = FakeRecorderFactory()
        farm = ListRecorderFarm(
            make_settings(),
            recorder_factory=factory,
            free_space_bytes=FakeFreeSpace(),
            recording_day_rule=rule,
            claim_book=claim_book,
        )

        farm.cycle(at(0), [listed("Qiqi")])

        assert claim_book.prepare_calls == [
            (datetime.date(2024, 1, 2), "Qiqi", "Qiqi")
        ]
        assert factory.made[0].settings.stream_username == "Qiqi"


# ---------------------------------------------------------------------------
# The program entry point
# ---------------------------------------------------------------------------

class FakeClock:
    """A clock whose sleep ends the loop, so no test ever waits."""

    def __init__(self, work_seconds=2.0, sleeps_before_stop=1):
        self.now = 0.0
        self.work_seconds = work_seconds
        self.sleeps_before_stop = sleeps_before_stop
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        if len(self.sleeps) >= self.sleeps_before_stop:
            raise KeyboardInterrupt


def run_program(
    monkeypatch,
    settings,
    replies,
    work_seconds=2.0,
    sleeps_before_stop=1,
    ffmpeg_found=True,
):
    """Patch every boundary ``main`` touches and return what happened.

    *replies* is the list the faked fetch hands out, one per iteration; an
    exception instance is raised instead, which is how a failed request looks.
    """
    clock = FakeClock(work_seconds, sleeps_before_stop)
    calls = {
        "fetch": [],
        "cycles": [],
        "stop_alls": 0,
        "log_levels": [],
        "engine_settings": None,
    }

    def fetch(address, timeout):
        calls["fetch"].append((address, timeout))
        if not replies:
            raise AssertionError("the test gave main more cycles than replies")
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def check_ffmpeg(engine_settings):
        calls["engine_settings"] = engine_settings
        return ffmpeg_found

    class FakeFarm:
        def __init__(self, farm_settings, recording_day_rule=None):
            calls["farm_settings"] = farm_settings
            calls["recording_day_rule"] = recording_day_rule

        def cycle(self, moment, entries):
            calls["cycles"].append(entries)
            clock.now += work_seconds

        def stop_all(self):
            calls["stop_alls"] += 1

    monkeypatch.setattr(record_streams, "load_dotenv", lambda: None)
    monkeypatch.setattr(record_streams, "load_streams_settings", lambda: settings)
    monkeypatch.setattr(
        record_streams,
        "configure_logging",
        lambda level: calls["log_levels"].append(level),
    )
    monkeypatch.setattr(record_streams, "ffmpeg_available", check_ffmpeg)
    monkeypatch.setattr(record_streams, "ListRecorderFarm", FakeFarm)
    monkeypatch.setattr(record_streams, "load_day_schedule", lambda previous=None: None)
    monkeypatch.setattr(record_streams, "fetch_stream_list_text", fetch)
    monkeypatch.setattr(record_streams, "time", clock)
    return calls, clock


GOOD_REPLY = '[{"username": "Jevv", "stream": "http://bridge.test/1/camera.m3u8"}]'


class TestProgramEntry:
    """Startup checks, the poll loop, and the Ctrl+C way out."""

    def test_the_farm_gets_a_day_rule_that_follows_the_schedule(
        self, monkeypatch, caplog
    ):
        # The List Recorder reads the Schedule only for the Recording Day
        # answer: a moment after midnight inside a crossing range belongs to
        # the day the range began.
        caplog.set_level(logging.INFO)
        calls, _clock = run_program(monkeypatch, make_settings(), [GOOD_REPLY])

        def fake_schedule(previous=None):
            return parse_schedule('{"all": ["22:00-02:00"]}')

        monkeypatch.setattr(record_streams, "load_day_schedule", fake_schedule)

        record_streams.main()

        rule = calls["recording_day_rule"]
        assert rule is not None
        assert rule(datetime.datetime(2024, 1, 2, 1, 30)) == datetime.date(2024, 1, 1)
        assert rule(datetime.datetime(2024, 1, 2, 12, 0)) == datetime.date(2024, 1, 2)

    def test_the_schedule_is_read_again_on_every_poll(self, monkeypatch):
        # The reader re-reads the file every few seconds; the latch that stops
        # a running Clip moving lives with the recorder, not here.
        reads = []

        def fake_schedule(previous=None):
            reads.append(previous)
            return parse_schedule('{"all": ["00:00-23:59"]}')

        run_program(
            monkeypatch,
            make_settings(),
            [GOOD_REPLY, GOOD_REPLY],
            sleeps_before_stop=2,
        )
        monkeypatch.setattr(record_streams, "load_day_schedule", fake_schedule)

        record_streams.main()

        # Once before the loop, then again on each of its two polls.
        assert len(reads) == 3

    def test_an_edit_mid_run_reaches_the_day_rule_the_next_start_uses(
        self, monkeypatch
    ):
        # The rule handed to the farm reads the Schedule the loop currently
        # holds, so an edit applies from the next start. Clips already open
        # keep their day because the recorder latched it at their start.
        calls, _clock = run_program(
            monkeypatch,
            make_settings(),
            [GOOD_REPLY, GOOD_REPLY],
            sleeps_before_stop=2,
        )
        edits = iter(
            [
                parse_schedule('{"all": ["22:00-02:00"]}'),
                parse_schedule('{"all": ["12:00-14:00"]}'),
                parse_schedule('{"all": ["22:00-02:00"]}'),
            ]
        )

        monkeypatch.setattr(
            record_streams, "load_day_schedule", lambda previous=None: next(edits)
        )

        record_streams.main()

        rule = calls["recording_day_rule"]
        # The last edit the reader saw is the one the next start will use: a
        # moment after midnight inside that crossing range belongs to Monday.
        assert rule(datetime.datetime(2024, 1, 2, 1, 0)) == datetime.date(2024, 1, 1)


    def test_a_missing_recorder_program_exits_1_and_names_the_setting(
        self, monkeypatch, caplog
    ):
        caplog.set_level(logging.ERROR)
        calls, _clock = run_program(
            monkeypatch, make_settings(), [], ffmpeg_found=False
        )

        assert record_streams.main() == 1

        assert calls["fetch"] == []
        assert calls["stop_alls"] == 0
        assert any(
            record.levelno == logging.ERROR
            and "STREAMS_FFMPEG_PATH" in record.getMessage()
            for record in caplog.records
        )

    def test_the_startup_facts_are_logged_once(self, monkeypatch, caplog):
        caplog.set_level(logging.INFO)
        settings = make_settings(poll_seconds=5.0, clip_seconds=900, retry_limit=2)
        calls, _clock = run_program(monkeypatch, settings, [GOOD_REPLY])

        record_streams.main()

        text = "\n".join(messages(caplog))
        assert "http://127.0.0.1:8479/" in text
        assert (
            "Clips folder: D:\\Clips (each Listed Person records into a folder "
            "of their own inside it)" in text
        )
        assert "Poll interval: 5 seconds" in text
        assert "Clip length: 900 seconds" in text
        assert "Retry Limit: 2" in text
        assert calls["log_levels"] == ["INFO"]
        assert calls["engine_settings"].output_dir == r"D:\Clips"

    def test_ctrl_c_stops_every_child_and_exits_0(self, monkeypatch, caplog):
        caplog.set_level(logging.INFO)
        calls, _clock = run_program(monkeypatch, make_settings(), [GOOD_REPLY])

        assert record_streams.main() == 0

        assert calls["stop_alls"] == 1
        assert calls["cycles"] == [[listed("Jevv")]]
        assert any(
            "stopped the List Recorder" in text for text in messages(caplog)
        )

    def test_the_stop_signal_takes_the_same_way_out_as_ctrl_c(
        self, monkeypatch, caplog
    ):
        """The automator's ask is the console's stop signal, not a kill."""
        caplog.set_level(logging.INFO)
        calls, _clock = run_program(monkeypatch, make_settings(), [GOOD_REPLY])

        def stop_as_the_automator_asks(address, timeout):
            signal.raise_signal(signal.SIGBREAK)
            return GOOD_REPLY

        previous = signal.getsignal(signal.SIGBREAK)
        try:
            monkeypatch.setattr(
                record_streams, "fetch_stream_list_text", stop_as_the_automator_asks
            )
            assert record_streams.main() == 0
        finally:
            signal.signal(signal.SIGBREAK, previous)

        assert calls["stop_alls"] == 1
        assert any(
            "stopped the List Recorder" in text for text in messages(caplog)
        )

    def test_the_console_stop_event_takes_the_ctrl_c_way(self, monkeypatch):
        """A break event asks the main thread for the Ctrl+C it already knows."""
        handlers = []
        raised = []

        class FakeKernel32:
            def SetConsoleCtrlHandler(self, handler, add):
                handlers.append((handler, add))
                return 1

        monkeypatch.setattr(
            record_streams.signal, "raise_signal", lambda signum: raised.append(signum)
        )
        record_streams._register_console_stop_handler(FakeKernel32())

        assert handlers[-1][1] is True
        callback = handlers[-1][0]
        assert callback(record_streams._CTRL_BREAK_EVENT) == 1
        assert raised == [signal.SIGINT]
        assert callback(5) == 0
        assert raised == [signal.SIGINT]

    def test_one_request_is_fetched_with_the_poll_timeout(self, monkeypatch):
        settings = make_settings(poll_seconds=5.0)
        calls, _clock = run_program(monkeypatch, settings, [GOOD_REPLY])

        record_streams.main()

        assert calls["fetch"] == [("http://127.0.0.1:8479/", 5.0)]

    def test_the_loop_sleeps_the_rest_of_the_poll_interval(self, monkeypatch):
        settings = make_settings(poll_seconds=5.0)
        calls, clock = run_program(
            monkeypatch, settings, [GOOD_REPLY], work_seconds=2.0
        )

        record_streams.main()

        assert clock.sleeps == [3.0]

    def test_a_non_array_reply_reaches_the_cycle_as_unreadable(self, monkeypatch):
        calls, _clock = run_program(
            monkeypatch, make_settings(), ['{"username": "Jevv"}']
        )

        record_streams.main()

        assert calls["cycles"] == [None]

    def test_a_failed_request_reaches_the_cycle_as_unreadable(
        self, monkeypatch, caplog
    ):
        caplog.set_level(logging.ERROR)
        calls, _clock = run_program(
            monkeypatch,
            make_settings(),
            [OSError("connection refused"), GOOD_REPLY],
            sleeps_before_stop=2,
        )

        assert record_streams.main() == 0

        assert calls["cycles"] == [None, [listed("Jevv")]]
        assert calls["stop_alls"] == 1
        assert not [
            record for record in caplog.records if record.levelno == logging.ERROR
        ]

    def test_a_cycle_that_throws_never_ends_the_program(self, monkeypatch, caplog):
        caplog.set_level(logging.ERROR)

        class ExplodingFarm:
            def __init__(self, settings, recording_day_rule=None):
                pass

            def cycle(self, moment, entries):
                raise RuntimeError("boom")

            def stop_all(self):
                pass

        monkeypatch.setattr(record_streams, "load_dotenv", lambda: None)
        monkeypatch.setattr(
            record_streams, "load_streams_settings", lambda: make_settings()
        )
        monkeypatch.setattr(record_streams, "configure_logging", lambda level: None)
        monkeypatch.setattr(record_streams, "ffmpeg_available", lambda settings: True)
        monkeypatch.setattr(record_streams, "ListRecorderFarm", ExplodingFarm)
        monkeypatch.setattr(
            record_streams,
            "fetch_stream_list_text",
            lambda address, timeout: GOOD_REPLY,
        )
        monkeypatch.setattr(record_streams, "time", FakeClock())

        assert record_streams.main() == 0
        assert any(
            record.levelno == logging.ERROR
            and "while reading the Stream List" in record.getMessage()
            for record in caplog.records
        )
