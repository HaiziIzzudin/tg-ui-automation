"""Tests for publisher identity parsing, durable ID checks and the day CSV.

Everything here uses disposable temp folders, fake recorder children and fake
tools. No real recording, network request, recycle bin or archive is touched.
"""
import csv
import datetime
import io
import json
import os
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import record_streams
from core import day_folders
from core import recorder
from core import recording_identity
from core.recording_claims import RecordingClaimBook
from core.recording_identity import (
    IDENTITY_CSV_NAME,
    IDENTITY_HEADER,
    RecordingIdentityBook,
)
from core.stream_list import (
    ListedStream,
    parse_stream_list,
    parse_stream_list_reply,
)
from core.streams_config import StreamsSettings

DAY = datetime.date(2024, 1, 1)
GB = 1024 ** 3
TZ_PLUS = datetime.timezone(datetime.timedelta(hours=5, minutes=30))


def at(seconds=0, day=DAY):
    return datetime.datetime(day.year, day.month, day.day) + datetime.timedelta(
        seconds=seconds
    )


def make_farm_settings(tmp_path):
    return StreamsSettings(
        list_url="http://127.0.0.1:8479/",
        poll_seconds=5.0,
        output_dir=str(tmp_path),
        clip_seconds=900,
        reconnect_seconds=5.0,
        retry_limit=2,
        retry_reset_seconds=120.0,
        ffmpeg_path="ffmpeg",
        disk_warn_gb=10.0,
        disk_stop_gb=2.0,
        log_level="INFO",
    )


class FarmEngine:
    def __init__(self, settings, start_ok=True):
        self.settings = settings
        self.start_ok = start_ok
        self.running = False
        self.starts = []
        self.stops = 0
        self.stop_ok = True

    def start(self, moment):
        self.starts.append(moment)
        if self.start_ok:
            self.running = True
            return True
        self.running = False
        return False

    def stop(self):
        self.stops += 1
        if self.stop_ok:
            self.running = False
        return self.stop_ok

    def stop_for_disk(self):
        self.stops += 1
        self.running = False
        return True

    def supervise(self, moment):
        pass

    def is_running(self):
        return self.running

    def status(self):
        return "running" if self.running else "stopped"


class FarmFactory:
    def __init__(self, start_ok=True):
        self.start_ok = start_ok
        self.made = []

    def __call__(self, settings):
        engine = FarmEngine(settings, self.start_ok)
        self.made.append(engine)
        return engine


def make_farm(tmp_path, start_ok=True):
    settings = make_farm_settings(tmp_path)
    factory = FarmFactory(start_ok)
    farm = record_streams.ListRecorderFarm(
        settings,
        recorder_factory=factory,
        free_space_bytes=lambda folder: 50 * GB,
        recording_day_rule=lambda moment: moment.date(),
        claim_book=RecordingClaimBook(str(tmp_path), ""),
    )
    return farm, factory


def parsed_entries(reply):
    parsed = parse_stream_list_reply(json.dumps(reply))
    assert parsed.is_array is True
    return parsed.entries


# ---------------------------------------------------------------------------
# Stream List identity parsing
# ---------------------------------------------------------------------------

class TestStreamListIdentity:
    def test_missing_and_null_ids_are_unknown(self):
        entries = parse_stream_list(
            '[{"username": "Old", "stream": "http://example.test/a.m3u8"},'
            ' {"username": "Null", "stream": "http://example.test/b.m3u8",'
            '  "telegram_user_id": null}]'
        )[0]

        assert entries == [
            ListedStream("Old", "http://example.test/a.m3u8", None),
            ListedStream("Null", "http://example.test/b.m3u8", None),
        ]

    def test_canonical_number_and_boundary_ids_are_accepted(self):
        for value in ("1", "1099511627775"):
            parsed = parse_stream_list_reply(
                json.dumps(
                    [
                        {
                            "username": "Good",
                            "stream": "http://example.test/a.m3u8",
                            "telegram_user_id": value,
                        }
                    ]
                )
            )
            assert parsed.is_array is True
            assert parsed.problems == []
            assert [entry.telegram_user_id for entry in parsed.entries] == [value]

    @pytest.mark.parametrize(
        "bad_value, snippet",
        [
            ("0", '"0"'),
            ("01", '"01"'),
            ("+1", '"+1"'),
            ("-1", '"-1"'),
            (" 1", '" 1"'),
            ("1 ", '"1 "'),
            ("١", '"١"'),
            ("abc", '"abc"'),
            ("1099511627776", '"1099511627776"'),
            (7, "7"),
            (True, "true"),
            (["1"], '["1"]'),
            ({"id": "1"}, '{"id": "1"}'),
        ],
    )
    def test_malformed_ids_make_only_that_item_ineligible(
        self, bad_value, snippet
    ):
        reply = (
            '[{"username": "Bad", "stream": "http://example.test/a.m3u8", '
            '"telegram_user_id": '
            + snippet
            + '}, {"username": "Good", "stream": "http://example.test/b.m3u8", '
            '"telegram_user_id": "42"}]'
        )
        parsed = parse_stream_list_reply(reply)

        assert parsed.is_array is True
        assert [entry.username for entry in parsed.entries] == ["Good"]
        assert len(parsed.problems) == 1
        assert "1" in parsed.problems[0]
        assert "telegram_user_id" in parsed.problems[0]
        assert "malformed" in parsed.problems[0]
        assert "0007" not in parsed.problems[0]
        assert parsed.malformed_usernames == ("Bad",)

    def test_url_is_never_used_to_infer_an_id(self):
        parsed = parse_stream_list_reply(
            json.dumps(
                [
                    {
                        "username": "Studio News",
                        "stream": "http://127.0.0.1:8479/-1/camera.m3u8",
                        "telegram_user_id": None,
                    },
                    {
                        "username": "No Field",
                        "stream": "http://127.0.0.1:8479/123456789/camera.m3u8",
                    },
                ]
            )
        )

        assert parsed.problems == []
        assert [entry.telegram_user_id for entry in parsed.entries] == [None, None]

    def test_compatible_duplicate_keeps_first_and_does_not_fill_blank_id(self):
        parsed = parse_stream_list_reply(
            json.dumps(
                [
                    {
                        "username": "Qiqi",
                        "stream": "http://example.test/first.m3u8",
                        "telegram_user_id": None,
                    },
                    {
                        "username": " Qiqi ",
                        "stream": "http://example.test/second.m3u8",
                        "telegram_user_id": "111",
                    },
                ]
            )
        )

        assert parsed.conflicting_usernames == ()
        assert len(parsed.entries) == 1
        assert parsed.entries[0] == ListedStream(
            "Qiqi", "http://example.test/first.m3u8", None
        )
        assert len(parsed.problems) == 1

    def test_conflicting_known_ids_hold_only_that_exact_name(self):
        parsed = parse_stream_list_reply(
            json.dumps(
                [
                    {
                        "username": "Qiqi",
                        "stream": "http://example.test/a.m3u8",
                        "telegram_user_id": "111",
                    },
                    {
                        "username": "Qiqi",
                        "stream": "http://example.test/b.m3u8",
                        "telegram_user_id": "222",
                    },
                    {
                        "username": "Other",
                        "stream": "http://example.test/c.m3u8",
                        "telegram_user_id": "222",
                    },
                ]
            )
        )

        assert [entry.username for entry in parsed.entries] == ["Other"]
        assert parsed.conflicting_usernames == ("Qiqi",)
        assert any("conflicting" in problem for problem in parsed.problems)
        assert any("2" in problem for problem in parsed.problems)

    def test_same_id_under_two_exact_names_is_not_a_duplicate(self):
        entries = parsed_entries(
            [
                {
                    "username": "Qiqi",
                    "stream": "http://example.test/a.m3u8",
                    "telegram_user_id": "777",
                },
                {
                    "username": "qiqi",
                    "stream": "http://example.test/b.m3u8",
                    "telegram_user_id": "777",
                },
            ]
        )

        assert [entry.username for entry in entries] == ["Qiqi", "qiqi"]
        assert [entry.telegram_user_id for entry in entries] == ["777", "777"]


# ---------------------------------------------------------------------------
# Farm identity rules
# ---------------------------------------------------------------------------

class TestFarmIdentity:
    def test_malformed_id_keeps_last_state_and_does_not_advance_absence(
        self, tmp_path, caplog
    ):
        farm, factory = make_farm(tmp_path)
        farm.cycle(at(0), [ListedStream("Qiqi", "http://example.test/a.m3u8", "111")])
        engine = factory.made[0]
        bad_reply = parsed_entries(
            [
                {
                    "username": "Qiqi",
                    "stream": "http://example.test/a.m3u8",
                    "telegram_user_id": "01",
                },
                {
                    "username": "New",
                    "stream": "http://example.test/n.m3u8",
                    "telegram_user_id": "oops",
                },
            ]
        )
        assert bad_reply == []

        farm.cycle(at(5), bad_reply)
        assert engine.stops == 0
        assert engine.running is True
        assert len(factory.made) == 1

        # One genuine miss after the malformed row is still only the first.
        farm.cycle(at(10), [])
        assert engine.stops == 0
        assert engine.running is True
        farm.cycle(at(15), [])
        assert engine.stops == 1

    def test_conflict_closes_active_survives_unreadable_and_clears(
        self, tmp_path
    ):
        farm, factory = make_farm(tmp_path)
        farm.cycle(at(0), [ListedStream("Qiqi", "http://example.test/a.m3u8", "111")])
        first = factory.made[0]
        conflict_entries = parsed_entries(
            [
                {
                    "username": "Qiqi",
                    "stream": "http://example.test/b.m3u8",
                    "telegram_user_id": "222",
                },
                {
                    "username": "Other",
                    "stream": "http://example.test/o.m3u8",
                    "telegram_user_id": "222",
                },
            ]
        )
        # Make the same exact name assert two different known IDs.
        conflicting = list(conflict_entries)
        conflicting.append(
            ListedStream("Qiqi", "http://example.test/c.m3u8", "111")
        )
        from core.stream_list import ListedEntries

        held_entries = ListedEntries(conflicting, conflicting_usernames=("Qiqi",))
        farm.cycle(at(5), held_entries)

        assert first.stops == 1
        assert len(factory.made) == 2
        other = factory.made[1]
        assert other.settings.stream_username == "Other"
        assert other.running is True

        # Unreadable reply keeps the hold and does not restart Qiqi.
        farm.cycle(at(10), None)
        assert len(factory.made) == 2

        # A later usable unambiguous row clears the hold and starts again.
        farm.cycle(
            at(15),
            [ListedStream("Qiqi", "http://example.test/a.m3u8", "111")],
        )
        assert len(factory.made) == 3
        assert factory.made[2].running is True

    def test_real_list_reader_passes_conflict_and_malformed_metadata_to_farm(
        self, tmp_path, monkeypatch
    ):
        farm, factory = make_farm(tmp_path)
        reply = json.dumps(
            [
                {
                    "username": "Qiqi",
                    "stream": "http://example.test/a.m3u8",
                    "telegram_user_id": "111",
                },
                {
                    "username": "Qiqi",
                    "stream": "http://example.test/b.m3u8",
                    "telegram_user_id": "222",
                },
                {
                    "username": "Bad",
                    "stream": "http://example.test/bad.m3u8",
                    "telegram_user_id": "01",
                },
                {
                    "username": "Other",
                    "stream": "http://example.test/o.m3u8",
                    "telegram_user_id": "333",
                },
            ]
        )
        monkeypatch.setattr(
            record_streams, "fetch_stream_list_text", lambda address, timeout: reply
        )
        entries = record_streams.read_list_entries("http://bridge.test/", 5.0)

        farm.cycle(at(0), entries)

        assert [engine.settings.stream_username for engine in factory.made] == ["Other"]
        assert entries.conflicting_usernames == ("Qiqi",)
        assert entries.malformed_usernames == ("Bad",)

    def test_presence_change_closes_and_starts_new_observation(
        self, tmp_path
    ):
        farm, factory = make_farm(tmp_path)
        farm.cycle(at(0), [ListedStream("Qiqi", "http://example.test/a.m3u8", None)])
        first = factory.made[0]
        assert first.settings.telegram_user_id is None
        assert first.settings.recording_identity_enabled is True

        farm.cycle(at(5), [ListedStream("Qiqi", "http://example.test/a.m3u8", "111")])
        second = factory.made[1]
        assert first.stops == 1
        assert second.settings.telegram_user_id == "111"
        assert second.running is True

        farm.cycle(at(10), [ListedStream("Qiqi", "http://example.test/a.m3u8", None)])
        third = factory.made[2]
        assert second.stops == 1
        assert third.settings.telegram_user_id is None
        assert third.running is True

    def test_presence_change_does_not_resurrect_a_given_up_person(
        self, tmp_path
    ):
        farm, factory = make_farm(tmp_path, start_ok=False)
        farm.cycle(at(0), [ListedStream("Qiqi", "http://example.test/a.m3u8", None)])
        farm.cycle(at(5), [ListedStream("Qiqi", "http://example.test/a.m3u8", None)])
        person = farm._people["Qiqi"]
        assert person.given_up is True
        made = len(factory.made)

        farm.cycle(at(10), [ListedStream("Qiqi", "http://example.test/a.m3u8", "111")])

        assert len(factory.made) == made
        assert person.given_up is True
        assert person.telegram_user_id == "111"

    def test_same_day_durable_conflict_holds_across_restarts_and_new_day_is_free(
        self, tmp_path
    ):
        settings = make_farm_settings(tmp_path)
        claim_book = RecordingClaimBook(str(tmp_path), "")
        factory = FarmFactory()
        farm = record_streams.ListRecorderFarm(
            settings,
            recorder_factory=factory,
            free_space_bytes=lambda folder: 50 * GB,
            recording_day_rule=lambda moment: moment.date(),
            claim_book=claim_book,
        )
        farm.cycle(at(0), [ListedStream("Qiqi", "http://example.test/a.m3u8", "111")])
        assert len(factory.made) == 1
        first = factory.made[0]

        farm.cycle(at(5), [ListedStream("Qiqi", "http://example.test/a.m3u8", "222")])
        assert first.stops == 1
        assert len(factory.made) == 1
        assert claim_book.lookup_identity(DAY, "Qiqi") == "111"

        # A fresh farm/restart on the same day stays held for the conflicting ID.
        factory2 = FarmFactory()
        farm2 = record_streams.ListRecorderFarm(
            settings,
            recorder_factory=factory2,
            free_space_bytes=lambda folder: 50 * GB,
            recording_day_rule=lambda moment: moment.date(),
            claim_book=RecordingClaimBook(str(tmp_path), ""),
        )
        farm2.cycle(at(10), [ListedStream("Qiqi", "http://example.test/a.m3u8", "222")])
        assert factory2.made == []

        # A new day has its own independent continuity check.
        next_day = DAY + datetime.timedelta(days=1)
        farm2.cycle(
            at(0, day=next_day),
            [ListedStream("Qiqi", "http://example.test/a.m3u8", "222")],
        )
        assert len(factory2.made) == 1
        assert factory2.made[0].settings.telegram_user_id == "222"

    def test_conflict_keeps_child_and_retries_stop_until_exit_confirmed(
        self, tmp_path
    ):
        from core.stream_list import ListedEntries

        farm, factory = make_farm(tmp_path)
        farm.cycle(at(0), [ListedStream("Qiqi", "http://example.test/a.m3u8", "111")])
        first = factory.made[0]
        first.stop_ok = False
        conflict = ListedEntries(
            [ListedStream("Qiqi", "http://example.test/b.m3u8", "222")],
            conflicting_usernames=("Qiqi",),
        )

        farm.cycle(at(5), conflict)
        assert first.stops == 1
        assert first.running is True
        assert "Qiqi" in farm._people
        assert "Qiqi" in farm._conflict_held
        assert len(factory.made) == 1

        # Unreadable and conflicting replies both retry the bounded closure
        # and never start a replacement while the old child is still alive.
        farm.cycle(at(10), None)
        assert first.stops == 2
        assert len(factory.made) == 1
        farm.cycle(at(15), conflict)
        assert first.stops == 3
        assert len(factory.made) == 1
        assert "Qiqi" in farm._people

        # Once exit is confirmed, the name leaves the live map but the conflict
        # hold still refuses replacement until an unambiguous usable row.
        first.stop_ok = True
        farm.cycle(at(20), conflict)
        assert first.running is False
        assert "Qiqi" not in farm._people
        assert "Qiqi" in farm._conflict_held
        assert len(factory.made) == 1

        farm.cycle(
            at(25),
            [ListedStream("Qiqi", "http://example.test/a.m3u8", "111")],
        )
        assert len(factory.made) == 2
        assert factory.made[1].running is True

    def test_conflict_hold_suppresses_replacement_after_clear_until_exit(
        self, tmp_path
    ):
        from core.stream_list import ListedEntries

        farm, factory = make_farm(tmp_path)
        farm.cycle(at(0), [ListedStream("Qiqi", "http://example.test/a.m3u8", "111")])
        first = factory.made[0]
        first.stop_ok = False
        conflict = ListedEntries(
            [ListedStream("Qiqi", "http://example.test/a.m3u8", "111")],
            conflicting_usernames=("Qiqi",),
        )
        farm.cycle(at(5), conflict)
        assert first.running is True

        # A later usable unambiguous row clears the hold, but the old child
        # still has to exit before a fresh one may start.
        farm.cycle(
            at(10),
            [ListedStream("Qiqi", "http://example.test/a.m3u8", "111")],
        )
        assert first.stops == 2
        assert first.running is True
        assert len(factory.made) == 1
        assert "Qiqi" in farm._people

        first.stop_ok = True
        farm.cycle(
            at(15),
            [ListedStream("Qiqi", "http://example.test/a.m3u8", "111")],
        )
        assert first.running is False
        assert len(factory.made) == 2
        assert factory.made[1].running is True

    def test_prior_valid_claim_without_id_still_works(self, tmp_path):
        settings = make_farm_settings(tmp_path)
        book = RecordingClaimBook(str(tmp_path), "")
        claim = book.prepare(DAY, "Old Name", "Old_Name").claim
        factory = FarmFactory()
        farm = record_streams.ListRecorderFarm(
            settings,
            recorder_factory=factory,
            free_space_bytes=lambda folder: 50 * GB,
            recording_day_rule=lambda moment: moment.date(),
            claim_book=book,
        )
        farm.cycle(
            at(0),
            [ListedStream("Old Name", "http://example.test/a.m3u8", "900")],
        )
        assert len(factory.made) == 1
        assert factory.made[0].settings.person_name == "Old_Name"
        assert factory.made[0].settings.telegram_user_id == "900"
        assert book.lookup_identity(DAY, "Old Name") == "900"
        assert os.path.basename(claim.folder_path) == "Old_Name"
        assert os.path.isdir(claim.folder_path)


# ---------------------------------------------------------------------------
# Durable identity claim under the per-day lock
# ---------------------------------------------------------------------------

class TestDurableIdentityClaim:
    def test_reserve_check_conflict_and_new_day(self, tmp_path):
        book = RecordingClaimBook(str(tmp_path), "")

        first = book.reserve_identity(DAY, "Qiqi", "111")
        assert first.ok is True
        assert first.telegram_user_id == "111"
        assert book.lookup_identity(DAY, "Qiqi") == "111"

        same = book.reserve_identity(DAY, "Qiqi", "111")
        assert same.ok is True
        assert same.conflict is False

        conflict = book.reserve_identity(DAY, "Qiqi", "222")
        assert conflict.ok is False
        assert conflict.conflict is True
        assert book.lookup_identity(DAY, "Qiqi") == "111"

        next_day = DAY + datetime.timedelta(days=1)
        other_day = book.reserve_identity(next_day, "Qiqi", "222")
        assert other_day.ok is True
        assert book.lookup_identity(next_day, "Qiqi") == "222"

        assert book.reserve_identity(DAY, "Other", None).ok is True
        assert book.lookup_identity(DAY, "Other") is None

        # The claim sits outside every Person Folder and is durable JSON.
        files = list((tmp_path / ".list_recorder_claims").rglob("*.json"))
        assert files
        assert all("20240101" not in str(path) or "identities" in str(path)
                   for path in files)

    def test_concurrent_starts_only_one_known_id_wins(self, tmp_path):
        book = RecordingClaimBook(str(tmp_path), "")
        barrier = threading.Barrier(2)
        results = []

        def worker(user_id):
            barrier.wait()
            results.append(book.reserve_identity(DAY, "Qiqi", user_id))

        threads = [
            threading.Thread(target=worker, args=("111",)),
            threading.Thread(target=worker, args=("222",)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert sum(1 for result in results if result.ok) == 1
        assert sum(1 for result in results if result.conflict) == 1
        assert book.lookup_identity(DAY, "Qiqi") in ("111", "222")

    def test_case_variant_names_have_independent_identity_claims(self, tmp_path):
        book = RecordingClaimBook(str(tmp_path), "")

        assert book.reserve_identity(DAY, "Qiqi", "111").ok is True
        assert book.reserve_identity(DAY, "qiqi", "111").ok is True
        assert book.reserve_identity(DAY, "Qiqi", "222").ok is False
        # The other exact name's claim is untouched by this conflict.
        assert book.lookup_identity(DAY, "qiqi") == "111"

    def test_corrupt_or_malformed_identity_claim_holds(self, tmp_path):
        book = RecordingClaimBook(str(tmp_path), "")
        book.reserve_identity(DAY, "Qiqi", "111")
        claim_file = next(
            (tmp_path / ".list_recorder_claims").rglob("identities/*.json")
        )
        claim_file.write_text('{"version": 1', encoding="utf-8")

        result = book.reserve_identity(DAY, "Qiqi", "111")

        assert result.ok is False
        assert "incomplete" in result.reason


# ---------------------------------------------------------------------------
# Recorder child output and CSV tests
# ---------------------------------------------------------------------------

class FakeInput:
    def write(self, data):
        pass

    def flush(self):
        pass


class FakeChild:
    def __init__(self, alive=True):
        self.stdin = FakeInput()
        self.stderr = None
        self.alive = alive
        self.on_wait = None

    def poll(self):
        return None if self.alive else 0

    def wait(self, timeout=None):
        self.alive = False
        if self.on_wait is not None:
            self.on_wait()
        return 0

    def terminate(self):
        self.alive = False

    def kill(self):
        self.alive = False


class Spawner:
    def __init__(self, actions):
        self.actions = list(actions)
        self.children = []
        self.commands = []

    def __call__(self, command, **kwargs):
        self.commands.append(command)
        child = FakeChild()
        self.children.append(child)
        if self.actions:
            action = self.actions.pop(0)
            if action is not None:
                action(child, command)
        return child


def write_clip(folder, name, size=12):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(b"x" * size)


def make_clock(monkeypatch, *moments):
    remaining = list(moments)

    def now():
        if len(remaining) > 1:
            return remaining.pop(0)
        return remaining[0]

    monkeypatch.setattr(recording_identity, "local_now", now)


def make_recorder_settings(
    tmp_path,
    username="Alif Naim",
    clean="Alif_Naim",
    user_id="123",
    day_rule=None,
):
    return recorder.RecorderSettings(
        stream_url="http://example.test/live.m3u8",
        output_dir=str(tmp_path),
        clip_seconds=60,
        reconnect_seconds=5.0,
        ffmpeg_path="ffmpeg",
        person_name=clean,
        clip_name_prefix=clean + "_",
        recording_day_rule=day_rule,
        retry_limit=2,
        stream_username=username,
        telegram_user_id=user_id,
        recording_identity_enabled=True,
    )


def read_csv(day_folder):
    path = Path(day_folder) / IDENTITY_CSV_NAME
    with open(path, "r", encoding="utf-8", newline="") as handle:
        return list(csv.reader(handle))


@pytest.fixture(autouse=True)
def recorder_boundaries(monkeypatch):
    monkeypatch.setattr(recorder, "choose_live_start_index", lambda url: -3)
    monkeypatch.setattr(recorder, "create_child_job", lambda: None)
    monkeypatch.setattr(recorder, "_children_job", recorder._ChildrenJobForRun())


class TestRecorderIdentityCsv:
    def test_normal_start_writes_exact_row_and_no_media_rename(
        self, tmp_path, monkeypatch
    ):
        make_clock(
            monkeypatch,
            datetime.datetime(
                2024, 1, 2, 1, 30, 5, 123456, tzinfo=TZ_PLUS
            ),
        )
        day = datetime.date(2024, 1, 1)
        folder = Path(
            day_folders.clip_folder_path(str(tmp_path), "", day, "Alif_Naim")
        )
        spawner = Spawner(
            [
                lambda child, command: write_clip(
                    folder, "Alif_Naim_20240101_013005.mp4", 20
                )
            ]
        )
        monkeypatch.setattr(recorder.subprocess, "Popen", spawner)
        settings = make_recorder_settings(
            tmp_path,
            day_rule=lambda moment: day,
        )
        rec = recorder.Recorder(settings)

        assert rec.start(at(0, day=datetime.date(2024, 1, 2))) is True
        rec.supervise(at(1, day=datetime.date(2024, 1, 2)))

        day_folder = Path(day_folders.day_folder_path(str(tmp_path), "", day))
        rows = read_csv(day_folder)
        assert rows == [
            list(IDENTITY_HEADER),
            [
                "2024-01-01",
                "2024-01-02T01:30:05.123456+05:30",
                "123",
                "Alif Naim",
                "Alif_Naim/Alif_Naim_20240101_013005.mp4",
            ],
        ]
        raw = (day_folder / IDENTITY_CSV_NAME).read_bytes()
        assert raw.decode("utf-8") == (
            ",".join(IDENTITY_HEADER)
            + "\n2024-01-01,2024-01-02T01:30:05.123456+05:30,123,"
            "Alif Naim,Alif_Naim/Alif_Naim_20240101_013005.mp4\n"
        )
        # No ID enters media names, and bookkeeping is outside the Person Folder.
        assert (folder / "Alif_Naim_20240101_013005.mp4").exists()
        assert not any("123" in path.name for path in folder.iterdir())
        assert not any(
            path.name == "recording-identity.csv" for path in folder.iterdir()
        )
        hidden_files = list((tmp_path / ".list_recorder_claims").rglob("*.json"))
        assert hidden_files
        assert all(
            not str(path).lower().startswith(str(folder).lower() + os.sep)
            for path in hidden_files
        )
        rec.stop()

    def test_no_output_failed_launch_and_pre_existing_file_make_no_row(
        self, tmp_path, monkeypatch
    ):
        make_clock(
            monkeypatch,
            at(0).astimezone(),
            at(10).astimezone(),
            at(50).astimezone(),
        )
        day_folder = Path(day_folders.day_folder_path(str(tmp_path), "", DAY))
        # No output at all.
        spawner = Spawner([None])
        monkeypatch.setattr(recorder.subprocess, "Popen", spawner)
        rec = recorder.Recorder(make_recorder_settings(tmp_path))
        assert rec.start(at(0)) is True
        rec.stop()
        assert not (day_folder / IDENTITY_CSV_NAME).exists()

        # Failed launch.
        def fail_popen(command, **kwargs):
            raise OSError("cannot spawn")

        monkeypatch.setattr(recorder.subprocess, "Popen", fail_popen)
        rec2 = recorder.Recorder(make_recorder_settings(tmp_path))
        assert rec2.start(at(1)) is False
        assert not (day_folder / IDENTITY_CSV_NAME).exists()

        # Pre-existing file is not output evidence.
        claim_book = RecordingClaimBook(str(tmp_path), "")
        claim_book.prepare(DAY, "Alif Naim", "Alif_Naim")
        folder = Path(
            day_folders.clip_folder_path(str(tmp_path), "", DAY, "Alif_Naim")
        )
        write_clip(folder, "Alif_Naim_20240101_000000.mp4", 30)
        spawner2 = Spawner([None])
        monkeypatch.setattr(recorder.subprocess, "Popen", spawner2)
        rec3 = recorder.Recorder(make_recorder_settings(tmp_path))
        assert rec3.start(at(50)) is True
        rec3.supervise(at(51))
        rec3.stop()
        assert not (day_folder / IDENTITY_CSV_NAME).exists()

    def test_zero_byte_file_waits_for_nonempty_and_split_adds_no_extra_row(
        self, tmp_path, monkeypatch
    ):
        make_clock(monkeypatch, at(0).astimezone())
        day = DAY
        folder = Path(
            day_folders.clip_folder_path(str(tmp_path), "", day, "Alif_Naim")
        )
        spawner = Spawner(
            [
                lambda child, command: write_clip(
                    folder, "Alif_Naim_20240101_000000.mp4", 0
                )
            ]
        )
        monkeypatch.setattr(recorder.subprocess, "Popen", spawner)
        rec = recorder.Recorder(make_recorder_settings(tmp_path))
        assert rec.start(at(0)) is True
        rec.supervise(at(1))
        day_folder = Path(day_folders.day_folder_path(str(tmp_path), "", day))
        assert not (day_folder / IDENTITY_CSV_NAME).exists()

        write_clip(folder, "Alif_Naim_20240101_000000.mp4", 25)
        rec.supervise(at(2))
        rows = read_csv(day_folder)
        assert len(rows) == 2
        assert rows[1][4] == "Alif_Naim/Alif_Naim_20240101_000000.mp4"

        # A routine split inside the same child adds no new row.
        write_clip(folder, "Alif_Naim_20240101_001500.mp4", 25)
        rec.supervise(at(3))
        assert len(read_csv(day_folder)) == 2
        rec.stop()

    def test_quick_exit_output_is_confirmed_during_stop(self, tmp_path, monkeypatch):
        make_clock(monkeypatch, at(0).astimezone())
        folder = Path(
            day_folders.clip_folder_path(str(tmp_path), "", DAY, "Alif_Naim")
        )
        spawner = Spawner(
            [
                lambda child, command: setattr(
                    child,
                    "on_wait",
                    lambda: write_clip(
                        folder, "Alif_Naim_20240101_000000.mp4", 18
                    ),
                )
            ]
        )
        monkeypatch.setattr(recorder.subprocess, "Popen", spawner)
        rec = recorder.Recorder(make_recorder_settings(tmp_path))
        assert rec.start(at(0)) is True

        rec.stop()

        day_folder = Path(day_folders.day_folder_path(str(tmp_path), "", DAY))
        rows = read_csv(day_folder)
        assert len(rows) == 2
        assert rows[1][4] == "Alif_Naim/Alif_Naim_20240101_000000.mp4"

    def test_quick_exit_output_is_confirmed_on_supervise(self, tmp_path, monkeypatch):
        make_clock(monkeypatch, at(0).astimezone())
        folder = Path(
            day_folders.clip_folder_path(str(tmp_path), "", DAY, "Alif_Naim")
        )

        def action(child, command):
            write_clip(folder, "Alif_Naim_20240101_000000.mp4", 18)
            child.alive = False

        spawner = Spawner([action])
        monkeypatch.setattr(recorder.subprocess, "Popen", spawner)
        rec = recorder.Recorder(make_recorder_settings(tmp_path))
        assert rec.start(at(0)) is True
        rec.supervise(at(1))

        day_folder = Path(day_folders.day_folder_path(str(tmp_path), "", DAY))
        assert len(read_csv(day_folder)) == 2

    def test_reconnect_reuses_latched_day_and_adds_sorted_row(
        self, tmp_path, monkeypatch
    ):
        day1 = datetime.date(2024, 1, 1)
        day2 = datetime.date(2024, 1, 2)
        current_rule_day = [day1]
        make_clock(
            monkeypatch,
            datetime.datetime(2024, 1, 1, 23, 59, 50, tzinfo=TZ_PLUS),
            datetime.datetime(2024, 1, 2, 0, 0, 10, tzinfo=TZ_PLUS),
        )
        folder = Path(
            day_folders.clip_folder_path(str(tmp_path), "", day1, "Alif_Naim")
        )
        spawner = Spawner(
            [
                lambda child, command: write_clip(
                    folder, "Alif_Naim_20240101_235950.mp4", 20
                ),
                lambda child, command: write_clip(
                    folder, "Alif_Naim_20240101_000010.mp4", 20
                ),
            ]
        )
        monkeypatch.setattr(recorder.subprocess, "Popen", spawner)
        settings = make_recorder_settings(
            tmp_path,
            day_rule=lambda moment: current_rule_day[0],
        )
        rec = recorder.Recorder(settings)
        assert rec.start(at(0, day=day1)) is True
        rec.supervise(at(1, day=day1))
        first = spawner.children[0]
        first.alive = False
        # The Schedule rule would now name day2, but the engine's latch keeps
        # the reconnect in day1's folder.
        current_rule_day[0] = day2
        rec.supervise(at(2, day=day2))
        rec.supervise(at(10, day=day2))
        rec.supervise(at(11, day=day2))

        day_folder = Path(day_folders.day_folder_path(str(tmp_path), "", day1))
        rows = read_csv(day_folder)
        assert [row[0] for row in rows[1:]] == ["2024-01-01", "2024-01-01"]
        assert rows[1][1].startswith("2024-01-01T23:59:50")
        assert rows[2][1].startswith("2024-01-02T00:00:10")
        assert rows[1][4] != rows[2][4]
        assert not (
            Path(day_folders.day_folder_path(str(tmp_path), "", day2))
            / IDENTITY_CSV_NAME
        ).exists()
        rec.stop()

    def test_identity_change_after_known_id_adds_blank_row_and_blocks_other_id(
        self, tmp_path, monkeypatch
    ):
        times = [
            datetime.datetime(2024, 1, 1, 0, 0, 1, tzinfo=TZ_PLUS),
            datetime.datetime(2024, 1, 1, 0, 1, 1, tzinfo=TZ_PLUS),
            datetime.datetime(2024, 1, 1, 0, 2, 1, tzinfo=TZ_PLUS),
        ]
        make_clock(monkeypatch, *times)
        folder = Path(
            day_folders.clip_folder_path(str(tmp_path), "", DAY, "Alif_Naim")
        )
        spawner = Spawner(
            [
                lambda child, command: write_clip(
                    folder, "Alif_Naim_20240101_000001.mp4", 10
                ),
                lambda child, command: write_clip(
                    folder, "Alif_Naim_20240101_000101.mp4", 10
                ),
                lambda child, command: write_clip(
                    folder, "Alif_Naim_20240101_000201.mp4", 10
                ),
            ]
        )
        monkeypatch.setattr(recorder.subprocess, "Popen", spawner)
        rec1 = recorder.Recorder(
            make_recorder_settings(tmp_path, user_id="111")
        )
        assert rec1.start(at(0)) is True
        rec1.stop()

        # A different known ID on the same day is durably vetoed.
        rec2 = recorder.Recorder(
            make_recorder_settings(tmp_path, user_id="222")
        )
        assert rec2.start(at(60)) is False
        assert len(spawner.commands) == 1

        # Unknown never borrows the saved ID and starts a blank-ID observation.
        rec3 = recorder.Recorder(
            make_recorder_settings(tmp_path, user_id=None)
        )
        assert rec3.start(at(120)) is True
        rec3.stop()

        day_folder = Path(day_folders.day_folder_path(str(tmp_path), "", DAY))
        rows = read_csv(day_folder)
        assert len(rows) == 3
        assert rows[1][2] == "111"
        assert rows[2][2] == ""
        assert rows[1][4] == "Alif_Naim/Alif_Naim_20240101_000001.mp4"
        assert rows[2][4] == "Alif_Naim/Alif_Naim_20240101_000101.mp4"

        # The other known ID is still held after all this.
        rec4 = recorder.Recorder(
            make_recorder_settings(tmp_path, user_id="222")
        )
        assert rec4.start(at(180)) is False

        # A new day admits the other ID independently.
        day2 = DAY + datetime.timedelta(days=1)
        folder2 = Path(
            day_folders.clip_folder_path(str(tmp_path), "", day2, "Alif_Naim")
        )
        make_clock(
            monkeypatch,
            datetime.datetime(2024, 1, 2, 0, 0, 3, tzinfo=TZ_PLUS),
        )
        spawner2 = Spawner(
            [
                lambda child, command: write_clip(
                    folder2, "Alif_Naim_20240102_000003.mp4", 10
                )
            ]
        )
        monkeypatch.setattr(recorder.subprocess, "Popen", spawner2)
        rec5 = recorder.Recorder(
            make_recorder_settings(
                tmp_path,
                user_id="222",
                day_rule=lambda moment: day2,
            )
        )
        assert rec5.start(at(0, day=day2)) is True
        rec5.stop()
        day_folder2 = Path(day_folders.day_folder_path(str(tmp_path), "", day2))
        rows2 = read_csv(day_folder2)
        assert rows2[1][0] == "2024-01-02"
        assert rows2[1][2] == "222"

    def test_normal_farm_start_reconnect_and_stop_writes_csv(
        self, tmp_path, monkeypatch
    ):
        make_clock(
            monkeypatch,
            datetime.datetime(2024, 1, 1, 0, 0, 1, tzinfo=TZ_PLUS),
            datetime.datetime(2024, 1, 1, 0, 0, 20, tzinfo=TZ_PLUS),
        )
        folder = Path(
            day_folders.clip_folder_path(str(tmp_path), "", DAY, "Alif_Naim")
        )
        spawner = Spawner(
            [
                lambda child, command: write_clip(
                    folder, "Alif_Naim_20240101_000001.mp4", 20
                ),
                lambda child, command: write_clip(
                    folder, "Alif_Naim_20240101_000020.mp4", 20
                ),
            ]
        )
        monkeypatch.setattr(recorder.subprocess, "Popen", spawner)
        settings = make_farm_settings(tmp_path)
        farm = record_streams.ListRecorderFarm(
            settings,
            recorder_factory=recorder.Recorder,
            free_space_bytes=lambda path: 50 * GB,
            recording_day_rule=lambda moment: moment.date(),
            claim_book=RecordingClaimBook(str(tmp_path), ""),
        )
        entry = ListedStream("Alif Naim", "http://example.test/a.m3u8", "123")

        farm.cycle(at(0), [entry])
        farm.cycle(at(5), [entry])
        assert len(spawner.children) == 1
        spawner.children[0].alive = False
        farm.cycle(at(10), [entry])
        farm.cycle(at(15), [entry])
        farm.cycle(at(16), [entry])
        farm.stop_all()

        day_folder = Path(day_folders.day_folder_path(str(tmp_path), "", DAY))
        rows = read_csv(day_folder)
        assert [row[4] for row in rows[1:]] == [
            "Alif_Naim/Alif_Naim_20240101_000001.mp4",
            "Alif_Naim/Alif_Naim_20240101_000020.mp4",
        ]
        assert sorted(path.name for path in folder.iterdir()) == [
            "Alif_Naim_20240101_000001.mp4",
            "Alif_Naim_20240101_000020.mp4",
        ]

    def test_unrelated_new_file_is_not_output_evidence_but_reserved_clip_is(
        self, tmp_path, monkeypatch
    ):
        make_clock(monkeypatch, at(0).astimezone())
        folder = Path(
            day_folders.clip_folder_path(str(tmp_path), "", DAY, "Alif_Naim")
        )
        spawner = Spawner([None])
        monkeypatch.setattr(recorder.subprocess, "Popen", spawner)
        rec = recorder.Recorder(make_recorder_settings(tmp_path))
        assert rec.start(at(0)) is True
        # A fresh unrelated file with the right prefix and a different name is
        # not this child's reserved first Clip.
        write_clip(folder, "Alif_Naim_20240101_000001.mp4", 25)
        rec.supervise(at(1))
        day_folder = Path(day_folders.day_folder_path(str(tmp_path), "", DAY))
        assert not (day_folder / IDENTITY_CSV_NAME).exists()

        # The exact reserved path becomes output evidence once nonempty.
        write_clip(folder, "Alif_Naim_20240101_000000.mp4", 25)
        rec.supervise(at(2))
        rows = read_csv(day_folder)
        assert len(rows) == 2
        assert rows[1][4] == "Alif_Naim/Alif_Naim_20240101_000000.mp4"
        rec.stop()

    def test_screen_recorder_does_not_write_the_identity_csv(
        self, tmp_path, monkeypatch
    ):
        make_clock(monkeypatch, at(0).astimezone())
        day_folder = Path(day_folders.day_folder_path(str(tmp_path), "", DAY))

        def action(child, command):
            folder = Path(os.path.dirname(command[-1]))
            write_clip(folder, "20240101_000000.mp4", 12)

        spawner = Spawner([action])
        monkeypatch.setattr(recorder.subprocess, "Popen", spawner)
        settings = recorder.RecorderSettings(
            stream_url="http://example.test/live.m3u8",
            output_dir=str(tmp_path),
            clip_seconds=60,
            reconnect_seconds=5.0,
            ffmpeg_path="ffmpeg",
        )
        rec = recorder.Recorder(settings)
        assert rec.start(at(0)) is True
        rec.supervise(at(1))
        rec.stop()

        assert (day_folder / "20240101_000000.mp4").exists()
        assert not (day_folder / IDENTITY_CSV_NAME).exists()

    def test_quoting_non_latin_names_and_utf8(self, tmp_path, monkeypatch):
        username = 'محمد, Ali "x"'
        clean = "محمد"
        make_clock(
            monkeypatch,
            datetime.datetime(2024, 1, 1, 0, 0, 1, tzinfo=TZ_PLUS),
        )
        folder = Path(
            day_folders.clip_folder_path(str(tmp_path), "", DAY, clean)
        )
        filename = clean + "_20240101_000001.mp4"
        spawner = Spawner(
            [
                lambda child, command: write_clip(folder, filename, 10),
            ]
        )
        monkeypatch.setattr(recorder.subprocess, "Popen", spawner)
        rec = recorder.Recorder(
            make_recorder_settings(
                tmp_path,
                username=username,
                clean=clean,
                user_id="1099511627775",
            )
        )
        assert rec.start(at(0)) is True
        rec.stop()

        day_folder = Path(day_folders.day_folder_path(str(tmp_path), "", DAY))
        path = day_folder / IDENTITY_CSV_NAME
        text = path.read_text(encoding="utf-8")
        assert '"' in text
        rows = read_csv(day_folder)
        assert rows[1] == [
            "2024-01-01",
            "2024-01-01T00:00:01.000000+05:30",
            "1099511627775",
            username,
            clean + "/" + filename,
        ]


# ---------------------------------------------------------------------------
# Durable event book, ordering, locking, replay and destination checks
# ---------------------------------------------------------------------------

def make_identity_book(tmp_path, prefix=""):
    claim = RecordingClaimBook(str(tmp_path), prefix)
    prepared = claim.prepare(DAY, "Alif Naim", "Alif_Naim")
    assert prepared.ok is True
    book = RecordingIdentityBook(str(tmp_path), prefix, claim_book=claim)
    day_folder = Path(book.day_folder_path(DAY))
    return claim, book, day_folder


def confirm_event(book, username, user_id, started_at, first_clip, day=DAY):
    attempt = book.begin_attempt(
        day,
        username,
        user_id,
        started_at,
        str(book.day_folder_path(day)),
    )
    return attempt, book.confirm_attempt(attempt, first_clip)


class TestIdentityBookAndCsv:
    def test_sorts_by_start_instant_then_path_and_preserves_accepted_rows(
        self, tmp_path
    ):
        _claim, book, day_folder = make_identity_book(tmp_path)
        # An already accepted row with a valid header is preserved.
        accepted = (
            ",".join(IDENTITY_HEADER)
            + "\n2024-01-01,2024-01-01T00:00:00.000000+00:00,,Existing,"
            "Existing/Existing_20240101_000000.mp4\n"
        )
        (day_folder / IDENTITY_CSV_NAME).write_text(accepted, encoding="utf-8")

        confirm_event(
            book,
            "Alif Naim",
            "123",
            "2024-01-01T10:00:00.000000+05:00",
            "Alif_Naim/SecondByInstant.mp4",
        )
        confirm_event(
            book,
            "Alif Naim",
            "123",
            "2024-01-01T09:00:00.000000+00:00",
            "Alif_Naim/FirstByInstant.mp4",
        )
        confirm_event(
            book,
            "Alif Naim",
            "123",
            "2024-01-01T09:00:00.000000+00:00",
            "Alif_Naim/AnotherAtSameInstant.mp4",
        )

        rows = read_csv(day_folder)
        assert rows[0] == list(IDENTITY_HEADER)
        assert [row[4] for row in rows[1:]] == [
            "Existing/Existing_20240101_000000.mp4",
            "Alif_Naim/SecondByInstant.mp4",
            "Alif_Naim/AnotherAtSameInstant.mp4",
            "Alif_Naim/FirstByInstant.mp4",
        ]

    def test_locked_publish_keeps_previous_csv_and_replays_event_once(
        self, tmp_path, monkeypatch
    ):
        _claim, book, day_folder = make_identity_book(tmp_path)
        _attempt1, result1 = confirm_event(
            book,
            "Alif Naim",
            "123",
            "2024-01-01T00:00:01.000000+00:00",
            "Alif_Naim/first.mp4",
        )
        assert result1.event_durable and result1.published
        previous = (day_folder / IDENTITY_CSV_NAME).read_bytes()

        csv_path = day_folder / IDENTITY_CSV_NAME
        real_replace = os.replace
        locked = [True]

        def maybe_locked(source, destination):
            if locked[0] and os.path.normcase(str(destination)) == os.path.normcase(
                str(csv_path)
            ):
                raise PermissionError("CSV destination is locked")
            return real_replace(source, destination)

        monkeypatch.setattr(recording_identity.os, "replace", maybe_locked)
        _attempt2, result2 = confirm_event(
            book,
            "Alif Naim",
            None,
            "2024-01-01T00:00:02.000000+00:00",
            "Alif_Naim/second.mp4",
        )
        assert result2.event_durable is True
        assert result2.published is False
        assert (day_folder / IDENTITY_CSV_NAME).read_bytes() == previous
        # The confirmed event and pending snapshot remain durable for retry.
        hidden = tmp_path / ".list_recorder_claims"
        assert list(hidden.rglob("*.json"))
        assert list(hidden.rglob("publish-pending.json"))

        locked[0] = False
        # A fresh book (restart) reconciles and publishes once.
        restarted = RecordingIdentityBook(
            str(tmp_path), "", claim_book=book.claim_book
        )
        assert restarted.reconcile_day(DAY) is True
        rows = read_csv(day_folder)
        assert [row[4] for row in rows[1:]] == [
            "Alif_Naim/first.mp4",
            "Alif_Naim/second.mp4",
        ]
        # Repeating reconciliation never duplicates a row.
        assert restarted.reconcile_day(DAY) is True
        assert len(read_csv(day_folder)) == 3

    def test_interrupted_state_commit_replays_without_duplicates(
        self, tmp_path, monkeypatch
    ):
        _claim, book, day_folder = make_identity_book(tmp_path)
        real_write_json = recording_identity._write_json_atomic
        fail_once = [True]

        def flaky_write(path, payload):
            if (
                fail_once[0]
                and str(path).replace("\\", "/").endswith(
                    "identity/published.json"
                )
            ):
                fail_once[0] = False
                raise OSError("simulated interruption")
            return real_write_json(path, payload)

        monkeypatch.setattr(recording_identity, "_write_json_atomic", flaky_write)
        _attempt, result = confirm_event(
            book,
            "Alif Naim",
            "123",
            "2024-01-01T00:00:01.000000+00:00",
            "Alif_Naim/first.mp4",
        )
        assert result.event_durable is True
        assert result.published is False
        # The CSV replace succeeded before the state write failed.
        assert read_csv(day_folder)[1][4] == "Alif_Naim/first.mp4"

        monkeypatch.setattr(recording_identity, "_write_json_atomic", real_write_json)
        restarted = RecordingIdentityBook(
            str(tmp_path), "", claim_book=book.claim_book
        )
        assert restarted.reconcile_day(DAY) is True
        rows = read_csv(day_folder)
        assert [row[4] for row in rows[1:]] == ["Alif_Naim/first.mp4"]
        assert restarted.reconcile_day(DAY) is True
        assert len(read_csv(day_folder)) == 2

    def test_busy_day_lock_keeps_confirmed_event_durable_for_replay(
        self, tmp_path, monkeypatch
    ):
        import contextlib

        _claim, book, day_folder = make_identity_book(tmp_path)
        attempt = book.begin_attempt(
            DAY,
            "Alif Naim",
            "123",
            "2024-01-01T00:00:01.000000+00:00",
            str(book.day_folder_path(DAY)),
        )
        real_locked_day = book._locked_day

        @contextlib.contextmanager
        def busy_lock(_day):
            yield False

        monkeypatch.setattr(book, "_locked_day", busy_lock)
        result = book.confirm_attempt(attempt, "Alif_Naim/short.mp4")

        assert result.event_durable is True
        assert result.published is False
        assert "busy" in result.reason.casefold()
        event_path = (
            Path(tmp_path)
            / ".list_recorder_claims"
            / book.claim_book.day_key(DAY)
            / "identity"
            / "events"
            / (attempt.attempt_id + ".json")
        )
        assert event_path.is_file()
        assert not (day_folder / IDENTITY_CSV_NAME).exists()

        monkeypatch.setattr(book, "_locked_day", real_locked_day)
        assert book.reconcile_day(DAY) is True
        rows = read_csv(day_folder)
        assert [row[4] for row in rows[1:]] == ["Alif_Naim/short.mp4"]
        assert book.reconcile_day(DAY) is True
        assert len(read_csv(day_folder)) == 2

    def test_same_event_confirmed_twice_is_deduplicated_by_event_id(
        self, tmp_path
    ):
        _claim, book, day_folder = make_identity_book(tmp_path)
        attempt = book.begin_attempt(
            DAY,
            "Alif Naim",
            "123",
            "2024-01-01T00:00:01.000000+00:00",
            str(book.day_folder_path(DAY)),
        )
        first = book.confirm_attempt(attempt, "Alif_Naim/first.mp4")
        second = book.confirm_attempt(attempt, "Alif_Naim/first.mp4")
        assert first.event_durable and second.event_durable
        assert len(read_csv(day_folder)) == 2

    def test_unowned_day_folder_holds_publication_until_owned(self, tmp_path):
        claim = RecordingClaimBook(str(tmp_path), "")
        book = RecordingIdentityBook(str(tmp_path), "", claim_book=claim)
        day_folder = Path(day_folders.day_folder_path(str(tmp_path), "", DAY))
        day_folder.mkdir(parents=True)

        _attempt, result = confirm_event(
            book,
            "Alif Naim",
            "123",
            "2024-01-01T00:00:01.000000+00:00",
            "Alif_Naim/first.mp4",
        )

        assert result.event_durable is True
        assert result.published is False
        assert not (day_folder / IDENTITY_CSV_NAME).exists()

        # Once the day has a real List Recording claim, the durable event
        # publishes without being guessed or duplicated.
        assert claim.prepare(DAY, "Alif Naim", "Alif_Naim").ok is True
        assert book.reconcile_day(DAY) is True
        assert len(read_csv(day_folder)) == 2

    def test_bad_existing_csv_or_directory_destination_is_not_adopted(
        self, tmp_path
    ):
        _claim, book, day_folder = make_identity_book(tmp_path)
        bad_csv = day_folder / IDENTITY_CSV_NAME
        bad_csv.write_text("wrong,header\n1,2\n", encoding="utf-8")

        _attempt, result = confirm_event(
            book,
            "Alif Naim",
            "123",
            "2024-01-01T00:00:01.000000+00:00",
            "Alif_Naim/first.mp4",
        )
        assert result.event_durable is True
        assert result.published is False
        assert bad_csv.read_text(encoding="utf-8") == "wrong,header\n1,2\n"

        # A destination directory is refused too, never replaced.
        bad_csv.unlink()
        bad_csv.mkdir()
        _attempt2, result2 = confirm_event(
            book,
            "Alif Naim",
            "123",
            "2024-01-01T00:00:02.000000+00:00",
            "Alif_Naim/second.mp4",
        )
        assert result2.event_durable is True
        assert result2.published is False
        assert bad_csv.is_dir()

    def test_concurrent_confirmed_events_publish_complete_snapshot(self, tmp_path):
        claim, book_one, day_folder = make_identity_book(tmp_path)
        book_two = RecordingIdentityBook(
            str(tmp_path), "", claim_book=RecordingClaimBook(str(tmp_path), "")
        )
        attempt_one = book_one.begin_attempt(
            DAY,
            "Alif Naim",
            "123",
            "2024-01-01T00:00:01.000000+00:00",
            str(book_one.day_folder_path(DAY)),
        )
        attempt_two = book_two.begin_attempt(
            DAY,
            "Alif Naim",
            "123",
            "2024-01-01T00:00:02.000000+00:00",
            str(book_two.day_folder_path(DAY)),
        )
        barrier = threading.Barrier(2)
        results = []

        def worker(book, attempt, clip):
            barrier.wait()
            results.append(book.confirm_attempt(attempt, clip))

        threads = [
            threading.Thread(
                target=worker,
                args=(book_one, attempt_one, "Alif_Naim/one.mp4"),
            ),
            threading.Thread(
                target=worker,
                args=(book_two, attempt_two, "Alif_Naim/two.mp4"),
            ),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert len(results) == 2
        assert all(result.event_durable for result in results)
        rows = read_csv(day_folder)
        assert [row[4] for row in rows[1:]] == [
            "Alif_Naim/one.mp4",
            "Alif_Naim/two.mp4",
        ]

    def test_interrupted_pending_attempt_stays_unconfirmed_no_row(
        self, tmp_path, caplog
    ):
        _claim, book, day_folder = make_identity_book(tmp_path)
        attempt = book.begin_attempt(
            DAY,
            "Alif Naim",
            "123",
            "2024-01-01T00:00:01.000000+00:00",
            str(book.day_folder_path(DAY)),
        )
        del attempt

        restarted = RecordingIdentityBook(
            str(tmp_path), "", claim_book=book.claim_book
        )
        with caplog.at_level("WARNING"):
            assert restarted.reconcile_day(DAY) is True

        assert not (day_folder / IDENTITY_CSV_NAME).exists()
        assert any("unconfirmed" in record.getMessage() for record in caplog.records)
        attempt_files = list(
            (tmp_path / ".list_recorder_claims").rglob("attempts/*.json")
        )
        assert len(attempt_files) == 1
        payload = json.loads(attempt_files[0].read_text(encoding="utf-8"))
        assert payload["status"] == "unconfirmed"
        assert restarted.confirmed_events(DAY) == []

    def test_no_rewrite_on_unchanged_poll(self, tmp_path):
        _claim, book, day_folder = make_identity_book(tmp_path)
        confirm_event(
            book,
            "Alif Naim",
            "123",
            "2024-01-01T00:00:01.000000+00:00",
            "Alif_Naim/first.mp4",
        )
        before_stat = (day_folder / IDENTITY_CSV_NAME).stat()
        before_bytes = (day_folder / IDENTITY_CSV_NAME).read_bytes()

        assert book.retry_publish(DAY) is True
        assert book.reconcile_day(DAY) is True

        after_stat = (day_folder / IDENTITY_CSV_NAME).stat()
        assert (day_folder / IDENTITY_CSV_NAME).read_bytes() == before_bytes
        assert after_stat.st_mtime_ns == before_stat.st_mtime_ns


# ---------------------------------------------------------------------------
# Cleanup ignores the CSV
# ---------------------------------------------------------------------------

class TestCleanupIgnoresIdentityCsv:
    def test_csv_is_not_roster_media_or_left_behind(self, tmp_path):
        from test_cleanup_engine import (
            DAY as CLEANUP_DAY,
            DAY_FOLDER_NAME,
            FakeClock,
            FakeRecordingTool,
            make_engine,
        )

        day_folder = tmp_path / DAY_FOLDER_NAME
        person = day_folder / "Alif_Naim"
        person.mkdir(parents=True)
        clip = person / "Alif_Naim_20260105_000000.mp4"
        clip.write_bytes(b"clip bytes")
        csv_path = day_folder / IDENTITY_CSV_NAME
        csv_text = (
            ",".join(IDENTITY_HEADER)
            + "\n2026-01-05,2026-01-05T00:00:01.000000+00:00,123,"
            "Alif Naim,Alif_Naim/Alif_Naim_20260105_000000.mp4\n"
        )
        csv_path.write_text(csv_text, encoding="utf-8")
        bin_folder = tmp_path / "bin"
        bin_folder.mkdir()
        tool = FakeRecordingTool()
        engine = make_engine(day_folder, tool, bin_folder, FakeClock())

        layout = engine._discover()

        assert layout.people == ("Alif_Naim",)
        assert layout.person_names == ("Alif_Naim",)
        assert layout.screen_clips == ()
        assert layout.promoted_day_files == ()
        assert layout.unrecorded_day_files == ()
        assert layout.strays == ()
        assert layout.mismatched == ()
        assert engine._is_bookkeeping(str(csv_path)) is True
        left = engine._left_behind(layout)
        assert not any(IDENTITY_CSV_NAME in item for item in left)
        # Media name and CSV data are untouched by discovery.
        assert clip.read_bytes() == b"clip bytes"
        assert csv_path.read_text(encoding="utf-8") == csv_text

    def test_normal_cleanup_run_leaves_csv_out_of_files_and_media(self, tmp_path):
        from test_cleanup_engine import (
            DAY_FOLDER_NAME,
            EXIT_COMPLETE,
            FakeClock,
            FakeRecordingTool,
            make_engine,
            write_clip as write_cleanup_clip,
        )

        day_folder = tmp_path / DAY_FOLDER_NAME
        person = day_folder / "Alif_Naim"
        person.mkdir(parents=True)
        tool = FakeRecordingTool()
        clip_name = "Alif_Naim_20260105_000000.mp4"
        write_cleanup_clip(person, clip_name, tool)
        csv_path = day_folder / IDENTITY_CSV_NAME
        csv_text = (
            ",".join(IDENTITY_HEADER)
            + "\n2026-01-05,2026-01-05T00:00:01.000000+00:00,123,"
            "Alif Naim,Alif_Naim/" + clip_name + "\n"
        )
        csv_path.write_text(csv_text, encoding="utf-8")
        bin_folder = tmp_path / "bin"
        bin_folder.mkdir()
        engine = make_engine(day_folder, tool, bin_folder, FakeClock())

        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.messages
        assert csv_path.read_text(encoding="utf-8") == csv_text
        assert csv_path.is_file()
        assert not any(
            IDENTITY_CSV_NAME in str(path) for path in bin_folder.rglob("*")
        )
