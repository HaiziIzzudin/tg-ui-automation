"""List Recorder integration tests for the live recording policy."""
import datetime
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import record_streams
from core.recording_policy import (
    GitHubPolicySource,
    LocalPolicySource,
    PolicyDocument,
    PolicyRuntime,
    PolicySettings,
)
from core.recording_claims import ClaimLookup, ClaimResult
from core.recorder import (
    STATUS_DISK_STOP,
    STATUS_GAVE_UP,
    STATUS_RUNNING,
    STATUS_STOPPED,
    STATUS_WAITING,
)
from core.stream_list import ListedStream
from core.streams_config import StreamsSettings, load_policy_settings
from record_streams import ListRecorderFarm

GB = 1024 ** 3
_MONDAY = datetime.datetime(2024, 1, 1)


def at(seconds=0):
    return _MONDAY + datetime.timedelta(seconds=seconds)


def listed(name, address="http://bridge.test/1/camera.m3u8", telegram_user_id=None):
    return ListedStream(username=name, stream=address, telegram_user_id=telegram_user_id)


def document(allow_names=(), allow_ids=(), deny_names=(), deny_ids=()):
    return PolicyDocument(
        allow_usernames=tuple(allow_names),
        allow_telegram_user_ids=tuple(allow_ids),
        deny_usernames=tuple(deny_names),
        deny_telegram_user_ids=tuple(deny_ids),
    )


class FakeClock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now


class FakeRecorder:
    def __init__(self, settings, start_ok=True):
        self.settings = settings
        self.start_ok = start_ok
        self.running = False
        self.idle_status = STATUS_STOPPED
        self.starts = []
        self.stops = 0
        self.supervisions = []
        self.stop_ok = True
        self.stop_raises = False
        self.last_launch_held = False
        self.last_launch_hold_reason = None

    def start(self, moment):
        self.starts.append(moment)
        if self.start_ok:
            self.running = True
            self.last_launch_held = False
            return True
        self.running = False
        self.idle_status = STATUS_STOPPED
        return False

    def stop(self):
        self.stops += 1
        if self.stop_raises:
            raise RuntimeError("stop failed")
        if self.stop_ok:
            self.running = False
            self.idle_status = STATUS_STOPPED
            return True
        return False

    def stop_for_disk(self):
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


class FakeFactory:
    def __init__(self, start_ok=True):
        self.start_ok = start_ok
        self.made = []
        self.selective = None

    def __call__(self, settings):
        engine = FakeRecorder(settings, self.start_ok)
        if self.selective is not None:
            engine.start_ok = self.selective(settings)
        self.made.append(engine)
        return engine


class FakeSpace:
    def __init__(self, gigabytes=50.0):
        self.gigabytes = gigabytes

    def __call__(self, folder):
        return int(self.gigabytes * GB)


class _Claim:
    def __init__(self, day, username, clean_name):
        self.recording_day = day
        self.username = username
        self.clean_name = clean_name
        self.folder_path = rf"D:\Clips\{day.strftime('%Y%m%d')}\{clean_name}"
        self.folder_device = 1
        self.folder_inode = 1


class FakeClaimBook:
    def __init__(self):
        self.prepare_calls = []
        self.claims = {}
        self.reject = {}

    def lookup(self, day, username):
        claim = self.claims.get((day, username))
        if claim is None:
            return ClaimLookup("missing")
        return ClaimLookup("valid", claim=claim)

    def claimed_clean_names(self, day):
        return {
            claim.clean_name
            for (claim_day, _name), claim in self.claims.items()
            if claim_day == day
        }

    def prepare(self, day, username, clean_name):
        self.prepare_calls.append((day, username, clean_name))
        if username in self.reject:
            return ClaimResult(False, reason=self.reject[username])
        existing = self.claims.get((day, username))
        if existing is not None:
            return ClaimResult(True, claim=existing)
        for (claim_day, other), claim in self.claims.items():
            if claim_day == day and other != username and claim.clean_name == clean_name:
                return ClaimResult(False, reason="name clash")
        claim = _Claim(day, username, clean_name)
        self.claims[(day, username)] = claim
        return ClaimResult(True, claim=claim)

    def verify(self, claim):
        return True, ""

    def reserve_clip(self, *args, **kwargs):
        return ClaimResult(True)

    def reserve_identity(self, *args, **kwargs):
        return ClaimResult(True)


def make_settings(**overrides):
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


def make_runtime(
    clock=None,
    doc=None,
    source=None,
    valid=True,
    error="",
    max_age=10.0,
    local_path="",
):
    clock = clock or FakeClock()
    settings = PolicySettings(
        source="local",
        valid=valid,
        error=error,
        local_path=local_path,
        refresh_seconds=1.0,
        timeout_seconds=1.0,
        max_age_seconds=max_age,
    )
    runtime = PolicyRuntime(
        settings,
        source=source,
        clock=clock,
        auto_log_mode=False,
    )
    if doc is not None:
        runtime.accept_document(doc, at=clock.now)
    return runtime


def build_farm(
    runtime=None,
    start_ok=True,
    settings=None,
    claim_book=None,
):
    settings = settings or make_settings()
    factory = FakeFactory(start_ok)
    claims = claim_book or FakeClaimBook()
    farm = ListRecorderFarm(
        settings,
        recorder_factory=factory,
        free_space_bytes=FakeSpace(),
        claim_book=claims,
        policy_runtime=runtime,
    )
    return farm, factory, claims


def messages(caplog):
    return [record.getMessage() for record in caplog.records]


class TestOffAndColdStart:
    def test_off_creates_no_runtime_and_starts_normally(self):
        farm, factory, _claims = build_farm(runtime=None)
        farm.cycle(at(0), [listed("Jevv")])
        assert farm._policy_runtime is None
        assert len(factory.made) == 1
        assert factory.made[0].is_running()

    def test_enabled_cold_start_holds_all_new_children_without_claims(self, caplog):
        caplog.set_level(logging.WARNING)
        runtime = make_runtime(doc=None)
        farm, factory, claims = build_farm(runtime=runtime)
        farm.cycle(at(0), [listed("Jevv")])
        assert factory.made == []
        assert claims.prepare_calls == []
        assert any("held by the recording policy" in text for text in messages(caplog))
        assert any("no usable policy" in text for text in messages(caplog))

    def test_invalid_configuration_holds_starts_and_names_setting(self, caplog):
        caplog.set_level(logging.WARNING)
        runtime = make_runtime(
            valid=False, error="STREAMS_POLICY_LOCAL_PATH is required in local mode"
        )
        farm, factory, _claims = build_farm(runtime=runtime)
        farm.cycle(at(0), [listed("Jevv")])
        assert factory.made == []
        text = "\n".join(messages(caplog))
        assert "STREAMS_POLICY_LOCAL_PATH" in text
        assert "held" in text

    def test_empty_policy_admits_everyone_and_deny_all_excludes_everyone(self):
        runtime = make_runtime(doc=document())
        farm, factory, _claims = build_farm(runtime=runtime)
        farm.cycle(at(0), [listed("Jevv"), listed("Anna", "http://bridge.test/2.m3u8")])
        assert len(factory.made) == 2
        assert all(engine.is_running() for engine in factory.made)

        denied = make_runtime(doc=document(deny_names=["*"]))
        farm2, factory2, _claims2 = build_farm(runtime=denied)
        farm2.cycle(at(0), [listed("Jevv"), listed("Anna", "http://bridge.test/2.m3u8")])
        assert factory2.made == []

    def test_selector_grammar_and_ids_apply_to_listed_entries(self):
        runtime = make_runtime(
            doc=document(
                deny_names=["*_bot"],
                deny_ids=["888"],
                allow_names=["Allowed"],
            )
        )
        farm, factory, _claims = build_farm(runtime=runtime)
        farm.cycle(
            at(0),
            [
                listed("abc_bot", telegram_user_id="111"),
                listed("Allowed", telegram_user_id="888"),
                listed("AllowedToo", telegram_user_id="888"),
                listed("Allowed2", telegram_user_id="222"),
                listed("Other", telegram_user_id="333"),
            ],
        )
        started = [engine.settings.stream_username for engine in factory.made]
        assert started == []
        # Name allow admits a null-ID entry; ID deny still wins.
        farm2, factory2, _claims2 = build_farm(runtime=runtime)
        farm2.cycle(at(0), [listed("Allowed", telegram_user_id=None)])
        assert [e.settings.stream_username for e in factory2.made] == ["Allowed"]
        assert factory2.made[0].is_running()


class TestActiveExclusion:
    def test_new_exclusion_closes_active_child_without_duplicate_or_absence(
        self, caplog
    ):
        caplog.set_level(logging.INFO)
        clock = FakeClock(0.0)
        runtime = make_runtime(clock=clock, doc=document())
        farm, factory, claims = build_farm(runtime=runtime)
        farm.cycle(at(0), [listed("Jevv", telegram_user_id="123")])
        engine = factory.made[0]
        assert engine.is_running()

        runtime.accept_document(document(deny_ids=["123"]), at=clock.now)
        farm.cycle(at(5), [listed("Jevv", telegram_user_id="123")])
        assert engine.stops == 1
        assert not engine.is_running()
        assert len(factory.made) == 1
        assert len(claims.claims) == 1
        assert farm._people["Jevv"].misses == 0
        assert any("excludes Jevv" in text for text in messages(caplog))

        # Still excluded: no duplicate and no extra stop while not running.
        farm.cycle(at(10), [listed("Jevv", telegram_user_id="123")])
        assert engine.stops == 1
        assert len(factory.made) == 1

    def test_failed_list_poll_closes_active_child_using_last_fields(self):
        clock = FakeClock(0.0)
        runtime = make_runtime(clock=clock, doc=document())
        farm, factory, claims = build_farm(runtime=runtime)
        farm.cycle(at(0), [listed("Jevv", telegram_user_id="123")])
        engine = factory.made[0]

        runtime.accept_document(document(deny_ids=["123"]), at=clock.now)
        farm.cycle(at(5), None)
        assert engine.stops == 1
        assert not engine.is_running()
        assert len(factory.made) == 1
        assert len(claims.claims) == 1

    def test_newer_usable_fields_hold_the_new_identity_before_replacing(self):
        clock = FakeClock(0.0)
        runtime = make_runtime(clock=clock, doc=document(deny_ids=["999"]))
        farm, factory, _claims = build_farm(runtime=runtime)
        farm.cycle(at(0), [listed("Jevv", telegram_user_id="123")])
        engine = factory.made[0]
        assert engine.is_running()
        # A valid reply changes the ID to a denied one. Starts are held, so
        # the old child keeps its frozen identity and no replacement starts.
        farm.cycle(at(5), [listed("Jevv", telegram_user_id="999")])
        person = farm._people["Jevv"]
        assert engine.stops == 0
        assert engine.is_running()
        assert person.telegram_user_id == "123"
        assert len(factory.made) == 1
        # Once the policy allows the new identity, the newer fields are used:
        # the old child closes and the new observation starts.
        runtime.accept_document(document(), at=clock.now)
        farm.cycle(at(10), [listed("Jevv", telegram_user_id="999")])
        assert engine.stops == 1
        assert not engine.is_running()
        assert len(factory.made) == 2
        assert factory.made[1].settings.telegram_user_id == "999"
        assert factory.made[1].is_running()

    def test_identity_change_to_policy_held_identity_keeps_old_child(self):
        clock = FakeClock(0.0)
        runtime = make_runtime(clock=clock, doc=document())
        farm, factory, _claims = build_farm(runtime=runtime)
        farm.cycle(at(0), [listed("Jevv", telegram_user_id=None)])
        engine = factory.made[0]
        assert engine.is_running()
        # Policy becomes unavailable: starts are held, so a known-ID arrival
        # must not perform a metadata-only restart or close the old child.
        runtime.accept_document(document(), at=clock.now)
        clock.now = 20.0
        farm.cycle(at(5), [listed("Jevv", telegram_user_id="123")])
        assert engine.stops == 0
        assert engine.is_running()
        assert farm._people["Jevv"].telegram_user_id is None
        assert len(factory.made) == 1

    def test_unconfirmed_exit_suppresses_replacement_and_retries_closure(self, caplog):
        caplog.set_level(logging.INFO)
        clock = FakeClock(0.0)
        runtime = make_runtime(clock=clock, doc=document())
        farm, factory, _claims = build_farm(runtime=runtime)
        farm.cycle(at(0), [listed("Jevv")])
        engine = factory.made[0]
        engine.stop_ok = False  # stop returns but child is still running

        runtime.accept_document(document(deny_names=["Jevv"]), at=clock.now)
        farm.cycle(at(5), [listed("Jevv")])
        assert engine.stops == 1
        assert engine.is_running()
        assert len(factory.made) == 1
        assert farm._people["Jevv"].closure_pending is True
        assert any("Could not confirm" in text for text in messages(caplog))

        # Next reconciliation retries the bounded closure path.
        farm.cycle(at(10), [listed("Jevv")])
        assert engine.stops == 2
        assert len(factory.made) == 1

        engine.stop_ok = True
        farm.cycle(at(15), [listed("Jevv")])
        assert engine.stops == 3
        assert not engine.is_running()
        assert farm._people["Jevv"].closure_pending is False

        # Re-allow with a usable reply now starts one fresh child, no duplicate.
        runtime.accept_document(document(), at=clock.now)
        farm.cycle(at(20), [listed("Jevv")])
        assert len(factory.made) == 1
        assert engine.starts == [at(0), at(20)]
        assert engine.is_running()

    def test_stop_exception_is_reported_and_retried(self, caplog):
        caplog.set_level(logging.WARNING)
        clock = FakeClock(0.0)
        runtime = make_runtime(clock=clock, doc=document())
        farm, factory, _claims = build_farm(runtime=runtime)
        farm.cycle(at(0), [listed("Jevv")])
        engine = factory.made[0]
        engine.stop_raises = True
        runtime.accept_document(document(deny_names=["Jevv"]), at=clock.now)
        farm.cycle(at(5), None)
        assert engine.stops == 1
        assert farm._people["Jevv"].closure_pending is True
        engine.stop_raises = False
        engine.stop_ok = True
        farm.cycle(at(10), None)
        assert engine.stops == 2
        assert not engine.is_running()


class TestReallowAndRetryBudget:
    def test_reallow_requires_usable_list_membership(self):
        clock = FakeClock(0.0)
        runtime = make_runtime(clock=clock, doc=document())
        farm, factory, _claims = build_farm(runtime=runtime)
        entry = listed("Jevv")
        farm.cycle(at(0), [entry])
        runtime.accept_document(document(deny_names=["Jevv"]), at=clock.now)
        farm.cycle(at(5), [entry])
        assert len(factory.made) == 1

        # Re-allow while the Stream List is unreadable: no fresh child yet.
        runtime.accept_document(document(), at=clock.now)
        farm.cycle(at(10), None)
        assert len(factory.made) == 1

        # A usable reply confirming membership starts the fresh child.
        farm.cycle(at(15), [entry])
        assert len(factory.made) == 1
        assert factory.made[0].starts == [at(0), at(15)]
        assert factory.made[0].is_running()

    def test_given_up_does_not_reset_by_edit(self):
        clock = FakeClock(0.0)
        runtime = make_runtime(clock=clock, doc=document())
        farm, factory, _claims = build_farm(runtime=runtime, start_ok=False)
        farm.cycle(at(0), [listed("Jevv")])
        farm.cycle(at(5), [listed("Jevv")])
        person = farm._people["Jevv"]
        assert person.given_up is True
        assert len(factory.made) == 1
        starts = list(factory.made[0].starts)

        runtime.accept_document(document(deny_names=["Jevv"]), at=clock.now)
        farm.cycle(at(10), [listed("Jevv")])
        runtime.accept_document(document(), at=clock.now)
        farm.cycle(at(15), [listed("Jevv")])
        assert farm._people["Jevv"].given_up is True
        assert len(factory.made) == 1
        assert factory.made[0].starts == starts

    def test_policy_hold_neither_consumes_nor_resets_retry_attempts(self):
        clock = FakeClock(0.0)
        runtime = make_runtime(clock=clock, doc=document(), max_age=5.0)
        farm, factory, _claims = build_farm(runtime=runtime, start_ok=False)
        farm.cycle(at(0), [listed("Jevv")])
        person = farm._people["Jevv"]
        assert person.failed_starts == 1
        assert person.next_attempt == at(5)

        # Expire the policy before the retry is due.
        clock.now = 5.0
        farm.cycle(at(5), [listed("Jevv")])
        assert factory.made[0].starts == [at(0)]
        assert person.failed_starts == 1
        assert person.next_attempt == at(5)
        assert person.given_up is False

        # Recovery allows the next attempt; it fails and reaches the limit.
        runtime.accept_document(document(), at=clock.now)
        farm.cycle(at(10), [listed("Jevv")])
        assert factory.made[0].starts == [at(0), at(10)]
        assert person.failed_starts == 2
        assert person.given_up is True

    def test_unfiltered_observations_still_feed_absence_grace(self):
        clock = FakeClock(0.0)
        runtime = make_runtime(
            clock=clock, doc=document(deny_names=["Jevv"])
        )
        farm, factory, _claims = build_farm(runtime=runtime)
        farm.cycle(at(0), [listed("Jevv"), listed("Anna", "http://bridge.test/2.m3u8")])
        anna = factory.made[0]
        assert anna.is_running()
        assert "Jevv" not in farm._people  # never started while excluded

        # An allowed person later gets denied while running, then leaves.
        runtime.accept_document(document(), at=clock.now)
        farm.cycle(at(5), [listed("Jevv"), listed("Anna", "http://bridge.test/2.m3u8")])
        jevv = factory.made[1]
        runtime.accept_document(document(deny_names=["Jevv"]), at=clock.now)
        farm.cycle(at(10), [listed("Jevv"), listed("Anna", "http://bridge.test/2.m3u8")])
        assert jevv.stops == 1
        assert farm._people["Jevv"].misses == 0
        assert anna.stops == 0

        # One absent reply is still grace; two remove the excluded person.
        farm.cycle(at(15), [listed("Anna", "http://bridge.test/2.m3u8")])
        assert "Jevv" in farm._people
        assert farm._people["Jevv"].misses == 1
        farm.cycle(at(20), [listed("Anna", "http://bridge.test/2.m3u8")])
        assert "Jevv" not in farm._people
        assert anna.is_running()


class TestOtherLaunchPaths:
    def test_disk_recovery_rechecks_policy_before_starting(self):
        clock = FakeClock(0.0)
        runtime = make_runtime(clock=clock, doc=document(), max_age=10.0)
        settings = make_settings(disk_warn_gb=10.0, disk_stop_gb=2.0)
        factory = FakeFactory(True)
        claims = FakeClaimBook()
        space = FakeSpace(50.0)
        farm = ListRecorderFarm(
            settings,
            recorder_factory=factory,
            free_space_bytes=space,
            claim_book=claims,
            policy_runtime=runtime,
        )
        farm.cycle(at(0), [listed("Jevv")])
        engine = factory.made[0]
        assert engine.is_running()

        space.gigabytes = 0.5
        farm.cycle(at(5), [listed("Jevv")])
        assert not engine.is_running()
        assert engine.starts == [at(0)]

        # Disk recovers while the policy is expired: no start until fresh.
        clock.now = 10.0
        space.gigabytes = 50.0
        farm.cycle(at(10), [listed("Jevv")])
        assert engine.starts == [at(0)]
        assert not engine.is_running()

        runtime.accept_document(document(), at=clock.now)
        farm.cycle(at(15), [listed("Jevv")])
        assert engine.starts == [at(0), at(15)]
        assert engine.is_running()

    def test_address_replacement_rechecks_policy_and_starts_later(self):
        clock = FakeClock(0.0)
        runtime = make_runtime(clock=clock, doc=document(), max_age=10.0)
        farm, factory, _claims = build_farm(runtime=runtime)
        farm.cycle(at(0), [listed("Jevv", "http://bridge.test/old.m3u8")])
        old = factory.made[0]
        assert old.is_running()

        clock.now = 10.0
        farm.cycle(at(5), [listed("Jevv", "http://bridge.test/new.m3u8")])
        assert not old.is_running()
        assert len(factory.made) == 2
        new = factory.made[1]
        assert new.starts == []
        assert new.settings.stream_url == "http://bridge.test/new.m3u8"

        runtime.accept_document(document(), at=clock.now)
        farm.cycle(at(10), [listed("Jevv", "http://bridge.test/new.m3u8")])
        assert new.starts == [at(10)]
        assert new.is_running()
        assert old.starts == [at(0)]

    def test_engine_last_launch_hold_does_not_count_as_failed_attempt(self):
        class HeldRecorder(FakeRecorder):
            def start(self, moment):
                self.starts.append(moment)
                self.last_launch_held = True
                self.last_launch_hold_reason = "expired during check"
                return False

        factory = FakeFactory(True)
        factory.selective = None
        original_call = factory.__call__

        class HeldFactory(FakeFactory):
            def __call__(self, settings):
                engine = HeldRecorder(settings, True)
                self.made.append(engine)
                return engine

        runtime = make_runtime(clock=FakeClock(0.0), doc=document())
        factory = HeldFactory()
        farm = ListRecorderFarm(
            make_settings(),
            recorder_factory=factory,
            free_space_bytes=FakeSpace(),
            claim_book=FakeClaimBook(),
            policy_runtime=runtime,
        )
        farm.cycle(at(0), [listed("Jevv")])
        person = farm._people["Jevv"]
        assert person.failed_starts == 0
        assert person.next_attempt is None
        assert person.given_up is False


class TestFreshnessAndLocalEdits:
    def test_exact_expiry_holds_new_launches_without_stopping_running_child(self, caplog):
        caplog.set_level(logging.WARNING)
        clock = FakeClock(0.0)
        runtime = make_runtime(clock=clock, doc=document(), max_age=10.0)
        farm, factory, _claims = build_farm(runtime=runtime)
        farm.cycle(at(0), [listed("Jevv")])
        engine = factory.made[0]
        assert engine.is_running()

        clock.now = 9.999
        farm.cycle(at(5), [listed("Jevv")])
        assert engine.stops == 0
        assert engine.is_running()

        clock.now = 10.0
        farm.cycle(at(10), [listed("Jevv")])
        assert engine.stops == 0
        assert engine.is_running()
        assert len(factory.made) == 1
        assert any("expired" in text and "held" in text for text in messages(caplog))

        # A new person is held at exact expiry.
        farm.cycle(at(15), [listed("Jevv"), listed("New", "http://bridge.test/2.m3u8")])
        assert len(factory.made) == 1
        assert engine.is_running()

    def test_expiry_never_clears_an_accepted_exclusion(self):
        clock = FakeClock(0.0)
        runtime = make_runtime(
            clock=clock, doc=document(deny_names=["Jevv"]), max_age=10.0
        )
        farm, factory, _claims = build_farm(runtime=runtime)
        farm.cycle(at(0), [listed("Jevv")])
        assert factory.made == []
        clock.now = 10.0
        farm.cycle(at(5), [listed("Jevv")])
        assert factory.made == []
        # Also after an active child was excluded and then expiry passed.
        runtime.accept_document(document(), at=clock.now)
        farm.cycle(at(10), [listed("Jevv")])
        assert len(factory.made) == 1
        engine = factory.made[0]
        runtime.accept_document(document(deny_names=["Jevv"]), at=clock.now)
        clock.now += 100.0  # now long expired, still excluded by the last rules
        # Age is measured from acceptance time; expiry still cannot allow or
        # stop retrying the exclusion.
        farm.cycle(at(15), [listed("Jevv")])
        assert engine.stops == 1
        assert not engine.is_running()
        assert len(factory.made) == 1

    def test_stale_rules_still_apply_within_grace_and_allow_within_grace(self):
        clock = FakeClock(0.0)
        runtime = make_runtime(
            clock=clock,
            doc=document(deny_names=["Bad"], allow_names=["Good"]),
            max_age=10.0,
        )
        farm, factory, _claims = build_farm(runtime=runtime)
        farm.cycle(at(0), [listed("Good"), listed("Bad", "http://bridge.test/2.m3u8")])
        assert [e.settings.stream_username for e in factory.made] == ["Good"]
        good = factory.made[0]

        clock.now = 5.0
        runtime.mark_failure("synthetic failure", at=clock.now)
        farm.cycle(at(5), [listed("Good"), listed("Bad", "http://bridge.test/2.m3u8")])
        assert good.is_running()
        assert len(factory.made) == 1  # Bad still excluded from stale rules

    def test_live_local_file_edit_delete_and_recovery(self, tmp_path, caplog):
        caplog.set_level(logging.INFO)
        import json

        path = tmp_path / "policy.json"

        def write_doc(denyNames):
            payload = {
                "version": 1,
                "allow": {"usernames": [], "telegram_user_ids": []},
                "deny": {"usernames": list(denyNames), "telegram_user_ids": []},
            }
            path.write_bytes(json.dumps(payload).encode("utf-8"))

        write_doc([])
        clock = FakeClock(0.0)
        settings = PolicySettings(
            source="local",
            local_path=str(path),
            refresh_seconds=1.0,
            timeout_seconds=1.0,
            max_age_seconds=10.0,
        )
        runtime = PolicyRuntime(
            settings,
            source=LocalPolicySource(str(path), 65536),
            clock=clock,
            auto_log_mode=False,
        )
        runtime.refresh_now()
        farm, factory, _claims = build_farm(runtime=runtime)
        farm.cycle(at(0), [listed("Jevv")])
        engine = factory.made[0]
        assert engine.is_running()

        # Invalid reload keeps the last valid rules, so Jevv stays permitted.
        path.write_text("{broken", encoding="utf-8")
        clock.now = 2.0
        runtime.refresh_now()
        farm.cycle(at(5), [listed("Jevv")])
        assert engine.stops == 0

        # Atomic same-directory replacement adds a deny; applies on refresh.
        temp = tmp_path / "policy.tmp"
        payload = {
            "version": 1,
            "allow": {"usernames": [], "telegram_user_ids": []},
            "deny": {"usernames": ["Jevv"], "telegram_user_ids": []},
        }
        temp.write_bytes(json.dumps(payload).encode("utf-8"))
        temp.replace(path)
        clock.now = 3.0
        runtime.refresh_now()
        farm.cycle(at(10), [listed("Jevv")])
        assert engine.stops == 1
        assert not engine.is_running()
        assert len(factory.made) == 1

        # Deletion uses the in-process snapshot during grace: still excluded.
        path.unlink()
        clock.now = 4.0
        runtime.refresh_now()
        farm.cycle(at(15), [listed("Jevv")])
        assert len(factory.made) == 1

        # Recovery with a changed allow document permits a fresh child.
        write_doc(["Other"])
        runtime.refresh_now()
        farm.cycle(at(20), [listed("Jevv")])
        assert len(factory.made) == 1
        assert engine.starts == [at(0), at(20)]
        assert engine.is_running()


GITHUB_TOKEN = "ghp_FARM_SYNTHETIC_TOKEN"


class _GitHubResponse:
    def __init__(self, status=200, body=b"", headers=None):
        self.status = status
        self.code = status
        self._body = body
        self._index = 0
        self.headers = dict(headers or {})

    def read(self, amount=-1):
        if amount is None or amount < 0:
            data = self._body[self._index :]
            self._index = len(self._body)
            return data
        data = self._body[self._index : self._index + amount]
        self._index += len(data)
        return data

    def close(self):
        pass


class _GitHubTransport:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def __call__(self, url, headers, timeout):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class TestGitHubPolicyFarm:
    def _settings(self, tmp_path):
        return load_policy_settings(
            {
                "STREAMS_POLICY_SOURCE": "github",
                "STREAMS_POLICY_GITHUB_OWNER": "owner",
                "STREAMS_POLICY_GITHUB_REPO": "repo",
                "STREAMS_POLICY_GITHUB_PATH": "rules/policy.json",
                "STREAMS_POLICY_GITHUB_REF": "main",
                "STREAMS_POLICY_GITHUB_TOKEN": GITHUB_TOKEN,
                "STREAMS_POLICY_CACHE_PATH": str(tmp_path / "cache.json"),
                "STREAMS_POLICY_REFRESH_SECONDS": "1",
                "STREAMS_POLICY_TIMEOUT_SECONDS": "1",
                "STREAMS_POLICY_MAX_AGE_SECONDS": "10",
            }
        )

    def test_github_cold_outage_expiry_and_new_exclusion_never_kill_for_failure_alone(
        self, tmp_path, caplog
    ):
        caplog.set_level(logging.INFO)
        clock = FakeClock(0.0)
        import json

        def body(deny_names):
            return json.dumps(
                {
                    "version": 1,
                    "allow": {"usernames": [], "telegram_user_ids": []},
                    "deny": {"usernames": list(deny_names), "telegram_user_ids": []},
                }
            ).encode("utf-8")

        transport = _GitHubTransport(
            [
                _GitHubResponse(200, body(["Bad"]), {"ETag": '"one"'}),
                RuntimeError("offline SECRET"),
                _GitHubResponse(200, body(["Jevv"]), {"ETag": '"two"'}),
                _GitHubResponse(200, body([]), {"ETag": '"three"'}),
            ]
        )
        settings = self._settings(tmp_path)
        source = GitHubPolicySource(
            settings,
            transport=transport,
            clock=clock,
            wall_clock=lambda: 1766484000.0,
        )
        runtime = PolicyRuntime(
            settings, source=source, clock=clock, auto_log_mode=False
        )
        farm, factory, claims = build_farm(runtime=runtime)

        # Cold start holds every new child.
        farm.cycle(at(0), [listed("Jevv")])
        assert factory.made == []
        assert claims.prepare_calls == []

        assert runtime.refresh_now().ok is True
        farm.cycle(at(1), [listed("Jevv"), listed("Bad", "http://bridge.test/2.m3u8")])
        assert [e.settings.stream_username for e in factory.made] == ["Jevv"]
        engine = factory.made[0]
        assert engine.is_running()
        assert runtime.check("Jevv", None).state == "fresh"

        # An outage marks stale but never stops the running child by failure.
        clock.now = 5.0
        assert runtime.refresh_now().ok is False
        farm.cycle(at(5), [listed("Jevv")])
        assert engine.stops == 0
        assert engine.is_running()
        assert len(factory.made) == 1
        assert runtime.check("Jevv", None).state == "stale"

        # At exact expiry new launches (including engine admission) are held,
        # while the already running child is not stopped for failure alone.
        clock.now = 10.0
        admission_hold = engine.settings.launch_admission()
        assert admission_hold is not None
        assert "expired" in admission_hold
        farm.cycle(at(10), [listed("Jevv"), listed("New", "http://bridge.test/3.m3u8")])
        assert engine.stops == 0
        assert engine.is_running()
        assert len(factory.made) == 1
        assert runtime.check("New", None).state == "expired"

        # Recovery with a new denial closes the active child normally.
        clock.now = 11.0
        assert runtime.refresh_now().ok is True
        farm.cycle(at(11), [listed("Jevv")])
        assert engine.stops == 1
        assert not engine.is_running()
        assert len(factory.made) == 1
        assert len(claims.claims) == 1

        # A later valid edit re-allows Jevv after usable list membership.
        clock.now = 12.0
        assert runtime.refresh_now().ok is True
        farm.cycle(at(12), [listed("Jevv")])
        assert engine.starts == [at(1), at(12)]
        assert engine.is_running()
        text = "\n".join(messages(caplog))
        assert GITHUB_TOKEN not in text
        assert "SECRET" not in text

    def test_github_restart_uses_cache_within_grace_and_holds_after_expiry(
        self, tmp_path
    ):
        clock = FakeClock(0.0)
        wall = [1766484000.0]

        def wall_clock():
            return wall[0]

        import json

        payload = {
            "version": 1,
            "allow": {"usernames": [], "telegram_user_ids": []},
            "deny": {"usernames": ["Blocked"], "telegram_user_ids": []},
        }

        def body(deny_names):
            payload["deny"]["usernames"] = list(deny_names)
            return json.dumps(payload).encode("utf-8")

        settings = self._settings(tmp_path)
        first_transport = _GitHubTransport(
            [_GitHubResponse(200, body(["Blocked"]), {"ETag": '"cached"'})]
        )
        first_source = GitHubPolicySource(
            settings,
            transport=first_transport,
            clock=FakeClock(),
            wall_clock=wall_clock,
        )
        first_runtime = PolicyRuntime(
            settings,
            source=first_source,
            clock=FakeClock(),
            auto_log_mode=False,
        )
        assert first_runtime.refresh_now().ok is True

        # Restart 4 seconds later; the cached copy is stale but usable.
        wall[0] += 4.0
        offline = _GitHubTransport([RuntimeError("offline")])
        source = GitHubPolicySource(
            settings, transport=offline, clock=clock, wall_clock=wall_clock
        )
        runtime = PolicyRuntime(
            settings, source=source, clock=clock, auto_log_mode=False
        )
        farm, factory, claims = build_farm(runtime=runtime)
        assert runtime.check("Good", None).state == "stale"
        assert runtime.check("Blocked", None).excluded is True
        assert runtime.refresh_now().ok is False
        farm.cycle(at(0), [listed("Good"), listed("Blocked")])
        assert [e.settings.stream_username for e in factory.made] == ["Good"]
        assert claims.prepare_calls == [
            (at(0).date(), "Good", "Good")
        ]
        good = factory.made[0]
        assert good.is_running()

        # Age is monotonic after restore: exact expiry holds new starts.
        clock.now = 6.0
        farm.cycle(at(5), [listed("Good"), listed("Blocked"), listed("New", "http://bridge.test/2.m3u8")])
        assert good.stops == 0
        assert good.is_running()
        assert len(factory.made) == 1
        assert runtime.check("New", None).state == "expired"
