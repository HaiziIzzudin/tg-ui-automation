"""Windows picture-first cleanup: no sound-only/black rescue, proved stubs.

Every test drives the shared cleanup engine with generated fixture bytes, the
scripted recording tool, a substitute recycler and disposable roots only. Both
Windows entry paths (the hand run and the automator hand-off) are exercised.
"""
import datetime
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import daily_cleanup
import main
from core import cleanup_engine
from core import day_folders
from core import test_seam
from core.cleanup_engine import (
    DAY_NOTE_NAME,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    NOTE_BLACK,
    NOTE_EMPTY,
    NOTE_LOST,
    NOTE_PICTURELESS,
    NOTE_RECYCLED,
    NOTE_STUB,
)
from test_cleanup_engine import (
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    ready_index_check,
    summary_block,
    summary_payloads,
    write_clip,
)
from test_empty_clips import write_empty_clip


# A 36-byte metadata-only recorder MP4 stub: 24-byte ftyp + 12-byte incomplete
# moov header with four zero bytes. It has no mdat/moof and no unknown bytes.
FTYP_24 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2"
MOOV_12 = b"\x00\x00\x00\x0cmoov\x00\x00\x00\x00"
METADATA_STUB_36 = FTYP_24 + MOOV_12
# Same 36-byte size, but the second box is media payload: never a stub.
MEDIA_PAYLOAD_36 = FTYP_24 + b"\x00\x00\x00\x0cmdat\x00\x00\x00\x00"
UNKNOWN_36 = b"X" * 36


class TestStubStructuralProof:
    def _box(self, box_type, body, declared_size=None):
        size = declared_size if declared_size is not None else 8 + len(body)
        return size.to_bytes(4, "big") + box_type + body

    def test_valid_36_byte_metadata_stub_is_accepted(self):
        assert cleanup_engine.mp4_metadata_only_stub_bytes(METADATA_STUB_36) is True

    def test_metadata_box_with_arbitrary_payload_body_is_rejected(self):
        payload = self._box(b"mvhd", b"PAYLOAD-PAYLOAD-PAYLOAD")
        assert cleanup_engine.mp4_metadata_only_stub_bytes(FTYP_24 + payload) is False

    def test_incomplete_metadata_box_with_arbitrary_body_is_rejected(self):
        incomplete_mvhd = self._box(
            b"mvhd", b"B" * 24, declared_size=4096
        )
        assert (
            cleanup_engine.mp4_metadata_only_stub_bytes(
                FTYP_24 + incomplete_mvhd
            )
            is False
        )

    def test_recognized_leaf_metadata_boxes_validate_their_structure(self):
        def moov_with(child):
            return self._box(b"moov", child)

        assert (
            cleanup_engine.mp4_metadata_only_stub_bytes(
                FTYP_24 + self._box(b"free", b"\x00" * 8)
            )
            is True
        )
        assert (
            cleanup_engine.mp4_metadata_only_stub_bytes(
                FTYP_24 + moov_with(self._box(b"stts", b"\x00" * 8))
            )
            is True
        )
        assert (
            cleanup_engine.mp4_metadata_only_stub_bytes(
                FTYP_24 + self._box(b"free", b"NOT EMPTY")
            )
            is False
        )
        assert (
            cleanup_engine.mp4_metadata_only_stub_bytes(
                FTYP_24 + moov_with(self._box(b"stts", b"PAYLOAD!"))
            )
            is False
        )
        assert (
            cleanup_engine.mp4_metadata_only_stub_bytes(
                FTYP_24
                + moov_with(
                    self._box(b"url ", b"\x00\x00\x00\x00PAYLOAD")
                )
            )
            is False
        )


@pytest.fixture
def day_folder(tmp_path):
    folder = tmp_path / "Clips-20260105"
    folder.mkdir()
    return folder


@pytest.fixture
def tool():
    return FakeRecordingTool()


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def bin_folder(tmp_path):
    folder = tmp_path / "recycle-bin"
    folder.mkdir()
    return folder


def bin_names(bin_folder):
    return sorted(path.name for path in Path(bin_folder).iterdir())


def note_kinds(day_folder, kind):
    return [line for line in note_lines(day_folder) if line.startswith(kind)]


def write_zero_stub(folder, name):
    path = Path(folder) / name
    path.write_bytes(b"")
    return path


def write_metadata_stub(folder, name, data=METADATA_STUB_36):
    path = Path(folder) / name
    path.write_bytes(data)
    return path


def write_voice_clip(folder, name, tool, *, seconds=20.0, peak_db=-20.0):
    path = write_clip(folder, name, tool, frames=0, seconds=seconds)
    tool.pictureless.add(str(path))
    tool.peaks[str(path)] = peak_db
    return path


def build_failing_runner(tool):
    """Fail the copying join that writes the day file; every read succeeds."""
    from test_cleanup_engine import joins_the_day

    real = tool.__call__

    def run(command):
        if joins_the_day(command):
            return test_seam.LegacyCommandOutcome(1, "encoder failed")
        return real(command)

    return run


class TestStubClassification:
    def test_zero_byte_stub_settles_and_recycles_with_folder_closeout(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        stub = write_zero_stub(person, "Alice_260105_230000.mp4")

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not stub.exists()
        assert not person.exists()
        assert bin_names(bin_folder) == ["Alice", stub.name]
        assert not list(day_folder.glob("Alice_20260105_*.mp4"))
        assert len(note_kinds(day_folder, NOTE_STUB)) == 1
        assert note_kinds(day_folder, NOTE_LOST) == []
        assert note_kinds(day_folder, NOTE_EMPTY) == []
        assert any(
            item.startswith("Alice - Settled Day without output")
            for item in result.summary.group_outcomes
        )
        assert "missing=0" in summary_payloads(day_folder)[-1]
        assert "confirmed stub" in "\n".join(summary_block(day_folder))

    def test_metadata_only_36_byte_stub_settles_and_recycles(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        stub = write_metadata_stub(person, "Alice_260105_230000.mp4")

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not stub.exists()
        assert not person.exists()
        assert bin_names(bin_folder) == ["Alice", stub.name]
        assert len(note_kinds(day_folder, NOTE_STUB)) == 1
        assert "missing=0" in summary_payloads(day_folder)[-1]

    def test_unknown_bytes_same_size_are_not_a_stub_or_recycled(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        unknown = write_metadata_stub(
            person, "Alice_260105_230000.mp4", UNKNOWN_36
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert unknown.read_bytes() == UNKNOWN_36
        assert bin_names(bin_folder) == []
        assert note_kinds(day_folder, NOTE_STUB) == []

    def test_possible_media_payload_same_size_is_not_a_stub_or_recycled(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        media = write_metadata_stub(
            person, "Alice_260105_230000.mp4", MEDIA_PAYLOAD_36
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert media.read_bytes() == MEDIA_PAYLOAD_36
        assert bin_names(bin_folder) == []
        assert note_kinds(day_folder, NOTE_STUB) == []

    def test_stub_tool_fault_blocks_the_group_and_keeps_the_file(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        stub = write_zero_stub(person, "Alice_260105_230000.mp4")
        engine = make_engine(day_folder, tool, bin_folder, clock)
        real_run = engine._run
        calls = []

        class Incomplete:
            return_code = 1
            output = "Invalid data found when processing input\n"

        def incomplete_header(command):
            if command[-1] == str(stub):
                calls.append(command)
                from core.bounded_capture import CapturedOutcome, CollectorStats

                return CapturedOutcome(
                    return_code=1,
                    feed_complete=False,
                    diagnostic="Invalid data found when processing input\n",
                    diagnostic_truncated=False,
                    read_error="pipe closed",
                    facts=None,
                    stats=CollectorStats(0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
                )
            return real_run(command)

        engine._run = incomplete_header

        result = engine.run()

        assert calls
        assert result.exit_code == EXIT_STOPPED
        assert stub.exists()
        assert bin_names(bin_folder) == []
        assert note_kinds(day_folder, NOTE_STUB) == []
        assert note_kinds(day_folder, NOTE_LOST) == []

    def test_growing_stub_during_proof_blocks_the_group(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        stub = write_metadata_stub(person, "Alice_260105_230000.mp4")
        engine = make_engine(day_folder, tool, bin_folder, clock)
        real_run = engine._run
        grew = []
        seen = []

        def grow_during_probe(command):
            if command[-1] == str(stub):
                seen.append(command)
                # The first header read belongs to the ordinary health/stream
                # survey; grow the file during the dedicated stub proof read.
                if len(seen) >= 2 and not grew:
                    grew.append(True)
                    stub.write_bytes(METADATA_STUB_36 + b"\x00")
            return real_run(command)

        engine._run = grow_during_probe

        result = engine.run()

        assert grew
        assert result.exit_code == EXIT_STOPPED
        assert stub.exists()
        assert bin_names(bin_folder) == []
        assert note_kinds(day_folder, NOTE_STUB) == []


class TestPicturelessAndStubsInGroups:
    def test_stub_beside_a_real_picture_recycles_after_recorded_success(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        real = write_clip(
            person, "Alice_260105_230000.mp4", tool, frames=300, seconds=10.0
        )
        stub = write_metadata_stub(person, "Alice_260105_231000.mp4")

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (day_folder / "Alice_20260105_230000.mp4").is_file()
        assert not real.exists() and not stub.exists()
        assert not person.exists()
        assert sorted(bin_names(bin_folder)) == sorted(
            ["Alice", real.name, stub.name]
        )
        assert len(note_kinds(day_folder, NOTE_STUB)) == 1
        assert len(note_kinds(day_folder, NOTE_RECYCLED)) == 2
        assert "missing=0" in summary_payloads(day_folder)[-1]

    def test_sound_only_clip_is_omitted_and_recycled_beside_a_real_picture(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        real = write_clip(
            person, "Alice_260105_230000.mp4", tool, frames=300, seconds=10.0
        )
        voice = write_voice_clip(
            person, "Alice_260105_231000.mp4", tool, seconds=20.0
        )

        engine = make_engine(day_folder, tool, bin_folder, clock)
        result = engine.run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        day_file = day_folder / "Alice_20260105_230000.mp4"
        assert day_file.is_file()
        assert not real.exists()
        assert not voice.exists()
        assert sorted(bin_names(bin_folder)) == sorted(
            ["Alice", real.name, voice.name]
        )
        assert note_kinds(day_folder, NOTE_BLACK) == []
        assert len(note_kinds(day_folder, NOTE_PICTURELESS)) == 1
        assert "missing=0" in summary_payloads(day_folder)[-1]
        assert not result.summary.protected_originals
        assert not any(
            "color=c=black" in " ".join(command) for command in tool.commands
        )
        assert not tool.merge_commands()
        assert not person.exists()

    def test_all_sound_only_inputs_record_settled_day_without_output(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        first = write_voice_clip(
            person, "Alice_260105_230000.mp4", tool, seconds=20.0
        )
        second = write_voice_clip(
            person, "Alice_260105_231000.mp4", tool, seconds=15.0
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not list(day_folder.glob("Alice_20260105_*.mp4"))
        assert not first.exists() and not second.exists()
        assert sorted(bin_names(bin_folder)) == sorted(
            ["Alice", first.name, second.name]
        )
        assert note_kinds(day_folder, NOTE_BLACK) == []
        assert note_kinds(day_folder, NOTE_LOST) == []
        assert note_kinds(day_folder, NOTE_EMPTY) == []
        assert len(note_kinds(day_folder, NOTE_PICTURELESS)) == 2
        assert len(note_kinds(day_folder, NOTE_RECYCLED)) == 2
        assert result.summary.settled == 1
        assert result.summary.missing_seconds == 0.0
        assert "missing=0" in summary_payloads(day_folder)[-1]
        assert any(
            item.startswith("Alice - Settled Day without output")
            for item in result.summary.group_outcomes
        )
        assert not result.summary.protected_originals
        # A repeat run reports the settled day without writing anything.
        before = len(tool.commands)
        again = make_engine(day_folder, tool, bin_folder, clock).run()
        assert again.exit_code == EXIT_COMPLETE
        assert tool.commands[before:] == []
        assert again.summary.settled == 1

    def test_sound_only_and_stub_settle_and_recycle_both(self, day_folder, tool, bin_folder, clock):
        person = day_folder / "Alice"
        person.mkdir()
        voice = write_voice_clip(
            person, "Alice_260105_230000.mp4", tool, seconds=20.0
        )
        stub = write_zero_stub(person, "Alice_260105_231000.mp4")

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not stub.exists()
        assert not voice.exists()
        assert not person.exists()
        assert sorted(bin_names(bin_folder)) == sorted(
            ["Alice", stub.name, voice.name]
        )
        assert not result.summary.protected_originals

    def test_old_pictureless_note_is_rechecked_and_recycled(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        voice = write_voice_clip(
            person, "Alice_260105_230000.mp4", tool, seconds=20.0
        )
        (day_folder / DAY_NOTE_NAME).write_text(
            "PICTURELESS Alice/Alice_260105_230000.mp4  no recoverable picture "
            "was recorded in this Clip, but it holds real sound or other "
            "payload, so it was left out and its Original was kept\n",
            encoding="utf-8",
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not voice.exists()
        assert not person.exists()
        assert sorted(bin_names(bin_folder)) == sorted(
            ["Alice", voice.name]
        )
        assert len(note_kinds(day_folder, NOTE_PICTURELESS)) == 1
        assert len(note_kinds(day_folder, NOTE_RECYCLED)) == 1
        assert not result.summary.protected_originals

    def test_old_pictureless_leftover_after_recorded_day_is_recycled(
        self, day_folder, tool, bin_folder, clock
    ):
        result_file = day_folder / "Alice_20260105_230000.mp4"
        result_file.write_bytes(b"day bytes")
        tool.media[str(result_file)] = (300, 10.0)
        tool.converted[str(result_file)] = 300
        (day_folder / DAY_NOTE_NAME).write_text(
            "FIXED     Alice_20260105_230000.mp4  single-clip, 10.0 seconds\n"
            "PICTURELESS Alice/Alice_260105_231000.mp4  no recoverable picture "
            "was recorded in this Clip, but it holds real sound or other "
            "payload, so it was left out and its Original was kept\n",
            encoding="utf-8",
        )
        person = day_folder / "Alice"
        person.mkdir()
        voice = write_voice_clip(
            person, "Alice_260105_231000.mp4", tool, seconds=20.0
        )

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert result_file.read_bytes() == b"day bytes"
        assert not voice.exists()
        assert not person.exists()
        assert sorted(bin_names(bin_folder)) == sorted(
            ["Alice", voice.name]
        )
        assert len(note_kinds(day_folder, NOTE_PICTURELESS)) == 1
        assert len(note_kinds(day_folder, NOTE_RECYCLED)) == 1

    def test_replaced_audio_only_clip_is_held_pending_before_recycle(
        self, day_folder, tool, bin_folder, clock, monkeypatch
    ):
        person = day_folder / "Alice"
        person.mkdir()
        real = write_clip(
            person, "Alice_260105_230000.mp4", tool, frames=300, seconds=10.0
        )
        voice = write_voice_clip(
            person, "Alice_260105_231000.mp4", tool, seconds=20.0
        )
        voice_bytes = voice.read_bytes()
        replaced = []
        real_identity = cleanup_engine.file_content_identity

        def recycle(path):
            if not replaced and os.path.abspath(path) == os.path.abspath(str(real)):
                replaced.append(True)

                def changed_identity(candidate):
                    identity = real_identity(candidate)
                    if (
                        Path(candidate) == voice
                        and identity is not None
                        and isinstance(identity, dict)
                        and "sha256" in identity
                    ):
                        identity = dict(identity)
                        identity["sha256"] = "0" * 64
                    return identity

                monkeypatch.setattr(
                    cleanup_engine, "file_content_identity", changed_identity
                )
            shutil.move(
                str(path), os.path.join(str(bin_folder), os.path.basename(path))
            )

        result = make_engine(
            day_folder, tool, bin_folder, clock, recycle=recycle
        ).run()

        assert replaced
        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert voice.read_bytes() == voice_bytes
        assert bin_names(bin_folder) == [real.name]
        assert any(
            "Alice/Alice_260105_231000.mp4" in item
            for item in result.summary.pending_originals
        )

    def test_empty_only_and_stub_settles_retains_empty_and_recycles_stub(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        empty = write_empty_clip(
            person, "Alice_260105_230000.mp4", tool
        )
        stub = write_metadata_stub(person, "Alice_260105_231000.mp4")

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert empty.is_file()
        assert not stub.exists()
        assert person.is_dir()
        assert bin_names(bin_folder) == [stub.name]
        assert len(note_kinds(day_folder, NOTE_EMPTY)) == 1
        assert "missing=0" in summary_payloads(day_folder)[-1]
        assert any(
            "Alice/Alice_260105_230000.mp4" in item
            for item in result.summary.protected_originals
        )

    def test_stub_beside_undecided_or_failed_build_stays_pending(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        real = write_clip(
            person, "Alice_260105_230000.mp4", tool, frames=300, seconds=10.0
        )
        second = write_clip(
            person, "Alice_260105_230500.mp4", tool, frames=150, seconds=5.0
        )
        stub = write_zero_stub(person, "Alice_260105_231000.mp4")

        result = make_engine(
            day_folder,
            tool,
            bin_folder,
            clock,
            runner=build_failing_runner(tool),
        ).run()

        assert result.exit_code == EXIT_STOPPED
        assert real.is_file() and second.is_file() and stub.is_file()
        assert bin_names(bin_folder) == []
        assert len(note_kinds(day_folder, NOTE_STUB)) == 1
        assert note_kinds(day_folder, NOTE_RECYCLED) == []
        assert any(
            "Alice/Alice_260105_231000.mp4" in item
            for item in result.summary.pending_originals
        )
        assert person.is_dir()

    def test_stub_beside_a_recorded_result_recycles_after_identity_recheck(
        self, day_folder, tool, bin_folder, clock
    ):
        result_file = day_folder / "Alice_20260105_230000.mp4"
        result_file.write_bytes(b"day bytes")
        tool.media[str(result_file)] = (300, 10.0)
        tool.converted[str(result_file)] = 300
        (day_folder / DAY_NOTE_NAME).write_text(
            "FIXED     Alice_20260105_230000.mp4  single-clip, 10.0 seconds\n",
            encoding="utf-8",
        )
        person = day_folder / "Alice"
        person.mkdir()
        stub = write_metadata_stub(person, "Alice_260105_231000.mp4")

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert result_file.read_bytes() == b"day bytes"
        assert not stub.exists()
        assert not person.exists()
        assert bin_names(bin_folder) == ["Alice", stub.name]
        assert any(
            item.startswith("Alice - already verified result")
            for item in result.summary.group_outcomes
        )

    def test_replaced_stub_before_recycle_is_held_pending(
        self, day_folder, tool, bin_folder, clock, monkeypatch
    ):
        person = day_folder / "Alice"
        person.mkdir()
        real = write_clip(
            person, "Alice_260105_230000.mp4", tool, frames=300, seconds=10.0
        )
        stub = write_zero_stub(person, "Alice_260105_231000.mp4")
        stub_bytes = stub.read_bytes()
        replaced = []
        real_identity = cleanup_engine.file_content_identity

        def recycle(path):
            if not replaced and os.path.abspath(path) == os.path.abspath(str(real)):
                replaced.append(True)

                def changed_identity(candidate):
                    identity = real_identity(candidate)
                    if (
                        Path(candidate) == stub
                        and identity is not None
                        and isinstance(identity, dict)
                        and "sha256" in identity
                    ):
                        identity = dict(identity)
                        identity["sha256"] = "0" * 64
                    return identity

                monkeypatch.setattr(
                    cleanup_engine, "file_content_identity", changed_identity
                )
            shutil.move(
                str(path), os.path.join(str(bin_folder), os.path.basename(path))
            )

        result = make_engine(
            day_folder, tool, bin_folder, clock, recycle=recycle
        ).run()

        assert replaced
        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert stub.read_bytes() == stub_bytes
        assert not real.exists()
        assert (day_folder / "Alice_20260105_230000.mp4").is_file()
        assert bin_names(bin_folder) == [real.name]
        assert any(
            "Alice/Alice_260105_231000.mp4" in item
            for item in result.summary.pending_originals
        )
        assert person.is_dir()

    def test_partial_stub_recycle_failure_stays_pending_and_repeat_run_retries(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        first = write_zero_stub(person, "Alice_260105_230000.mp4")
        second = write_metadata_stub(person, "Alice_260105_231000.mp4")
        calls = []

        def recycle(path):
            calls.append(str(path))
            if os.path.abspath(path) == os.path.abspath(str(second)):
                raise OSError("file is held open")
            shutil.move(str(path), os.path.join(str(bin_folder), os.path.basename(path)))

        result = make_engine(
            day_folder, tool, bin_folder, clock, recycle=recycle
        ).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert not first.exists()
        assert second.exists()
        assert person.is_dir()
        assert bin_names(bin_folder) == [first.name]
        assert any(
            "Alice/Alice_260105_231000.mp4" in item
            for item in result.summary.pending_originals
        )
        assert note_kinds(day_folder, NOTE_STUB) and any(
            "could not be moved to the recycle bin" in line
            for line in note_lines(day_folder)
        )
        # The repeat run re-proves the remaining stub and recycles it.
        before = len(tool.commands)
        again = make_engine(day_folder, tool, bin_folder, clock).run()
        assert again.exit_code == EXIT_COMPLETE, again.reason
        assert not second.exists()
        assert not person.exists()
        assert tool.commands[before:] != []
        assert (bin_folder / second.name).is_file()

    def test_recoverable_corrupt_picture_is_still_healed_not_omitted(
        self, day_folder, tool, bin_folder, clock
    ):
        person = day_folder / "Alice"
        person.mkdir()
        damaged = write_clip(
            person, "Alice_260105_230000.mp4", tool, frames=300, seconds=10.0
        )
        tool.damaged_clips.add(str(damaged))
        tool.prefixes[str(damaged)] = 10.0

        result = make_engine(day_folder, tool, bin_folder, clock).run()

        assert result.exit_code == EXIT_COMPLETE, result.reason
        assert (day_folder / "Alice_20260105_230000.mp4").is_file()
        assert not damaged.exists()
        assert note_kinds(day_folder, NOTE_PICTURELESS) == []
        assert note_kinds(day_folder, NOTE_STUB) == []
        assert any(
            item.startswith("Alice - new result")
            for item in result.summary.group_outcomes
        )


class TestBothWindowsEntryPaths:
    def _run_entry(
        self, mode, day_folder, tool, bin_folder, clock, monkeypatch
    ):
        monkeypatch.setenv("STREAMS_DISK_WARN_GB", "0.002")
        monkeypatch.setenv("STREAMS_DISK_STOP_GB", "0.001")
        monkeypatch.setenv("CLEANUP_GATE", "off")
        monkeypatch.setattr(daily_cleanup, "configure_logging", lambda *a, **k: None)
        original = daily_cleanup.DayCleanup

        if not getattr(original, "_pictureless_entry_wrapper", False):
            def build(*args, **kwargs):
                kwargs.setdefault("runner", tool)
                kwargs.setdefault("rebuild_runner", tool)
                kwargs.setdefault("shape_reader", tool.shape)
                kwargs.setdefault("capability_probe", lambda: _Settings())
                kwargs.setdefault("index_check", ready_index_check)
                kwargs.setdefault(
                    "recycle",
                    lambda path: shutil.move(
                        path,
                        os.path.join(str(bin_folder), os.path.basename(path)),
                    ),
                )
                kwargs.setdefault("recycle_probe", lambda: None)
                kwargs.setdefault("free_space_bytes", lambda folder: 10 ** 13)
                kwargs.setdefault("clock", clock.monotonic)
                kwargs.setdefault("sleep", clock.sleep)
                kwargs.setdefault("growth_check_seconds", 0.0)
                return original(*args, **kwargs)

            build._pictureless_entry_wrapper = True
            monkeypatch.setattr(daily_cleanup, "DayCleanup", build)

        day_folder = Path(day_folder)
        if mode == "manual":
            return daily_cleanup.main([str(day_folder)])

        codes = []

        class Finished:
            def poll(self):
                return 0

        def spawn(day, program_path=None, interpreter=None):
            codes.append(daily_cleanup.main([day]))
            return Finished()

        day_name = day_folder.name
        folder_prefix = (
            day_name.rsplit("-", 1)[0] if "-" in day_name else ""
        )
        config = SimpleNamespace(
            recording_mode="long-living",
            cleanup_time=datetime.time(4, 0),
            recordings_dir=str(day_folder.parent),
            folder_prefix=folder_prefix,
        )
        monkeypatch.setattr(main, "config", config)
        monkeypatch.setattr(main, "launch_cleanup_process", spawn)
        monkeypatch.setattr(main, "_cleanup_trigger", None)
        monkeypatch.setattr(main, "_cleanup_child", None)
        day = day_folders.recording_day_from_folder_name(day_name)
        assert day is not None
        before = datetime.datetime.combine(
            day + datetime.timedelta(days=1), datetime.time(3, 59)
        )
        after = before.replace(hour=4, minute=0)
        main.hand_off_finished_day(before, None)
        main.hand_off_finished_day(after, None)
        assert len(codes) == 1
        return codes[0]

    @pytest.mark.parametrize("mode", ["manual", "automatic"])
    def test_all_stub_day_recycles_through_each_entry(
        self, mode, tmp_path, tool, bin_folder, clock, monkeypatch
    ):
        day_folder = tmp_path / "Clips-20260105"
        day_folder.mkdir()
        person = day_folder / "Alice"
        person.mkdir()
        stub = write_metadata_stub(person, "Alice_260105_230000.mp4")

        code = self._run_entry(
            mode, day_folder, tool, bin_folder, clock, monkeypatch
        )

        assert code == EXIT_COMPLETE
        assert not stub.exists()
        assert not person.exists()
        assert bin_names(bin_folder) == ["Alice", stub.name]

    @pytest.mark.parametrize("mode", ["manual", "automatic"])
    def test_sound_only_day_settles_without_output_through_each_entry(
        self, mode, tmp_path, tool, bin_folder, clock, monkeypatch
    ):
        day_folder = tmp_path / "Clips-20260105"
        day_folder.mkdir()
        person = day_folder / "Alice"
        person.mkdir()
        voice = write_voice_clip(
            person, "Alice_260105_230000.mp4", tool, seconds=10.0
        )

        code = self._run_entry(
            mode, day_folder, tool, bin_folder, clock, monkeypatch
        )

        assert code == EXIT_COMPLETE
        assert not voice.exists()
        assert not person.exists()
        assert bin_names(bin_folder) == sorted([person.name, voice.name])
        assert not list(day_folder.glob("Alice_20260105_*.mp4"))
        assert note_kinds(day_folder, NOTE_BLACK) == []
        assert any(
            "Settled Day without output" in line
            for line in summary_block(day_folder)
        )


class _Settings:
    ready = True
    identity = "ffmpeg test build"
    encoder = None
    reason = "the recording tool 'ffmpeg' is ready."
