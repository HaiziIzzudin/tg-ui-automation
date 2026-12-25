"""Ticket 02: protect healing decisions when measuring source time.

Every test drives the normal Daily Cleanup entry point with generated source
reports. The tests record the day accounting the engine assembles and the final
disposition, so missing proof on a healthy Clip can be told apart from damaged
footage, and healing's Missing Time from a recorder stop that never captured
seconds.
"""
import re
import sys
from fractions import Fraction
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from core import cleanup_checks
from core import cleanup_engine
from core import test_seam

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    REBUILD_WRITES_NOTHING,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    only_reads,
    snapshot,
    write_clip,
)

HEALTHY_NAME = "Alif_260105_230000.mp4"
OTHER_NAME = "Alif_260105_233000.mp4"
HEALTHY_RELATIVE = "Alif/" + HEALTHY_NAME


@pytest.fixture
def day_folder(tmp_path):
    folder = tmp_path / DAY_FOLDER_NAME
    folder.mkdir()
    return folder


@pytest.fixture
def tool():
    return FakeRecordingTool()


@pytest.fixture
def bin_folder(tmp_path):
    folder = tmp_path / "recycle-bin"
    folder.mkdir()
    return folder


@pytest.fixture
def clock():
    return FakeClock()


class DayCheck:
    """One real day-file check, plus the assembled inputs it was handed."""

    def __init__(self, measurement, coverage_floor, verdict):
        self.measurement = measurement
        self.coverage_floor = coverage_floor
        self.verdict = verdict


@pytest.fixture
def day_checks(monkeypatch):
    """Record every assembled day measurement while the real check still runs."""
    calls = []
    real_check = cleanup_checks.check_day_file

    def observe(measurement, *, coverage_floor=cleanup_checks.COVERAGE_FLOOR):
        verdict = real_check(measurement, coverage_floor=coverage_floor)
        calls.append(DayCheck(measurement, coverage_floor, verdict))
        return verdict

    monkeypatch.setattr(cleanup_checks, "check_day_file", observe)
    return calls


def damage(tool, path, *, readable, declared, pieces, damaged_pieces=()):
    """Script one damaged Clip through the same fake the ladder uses."""
    path = str(path)
    tool.damaged_clips.add(path)
    tool.prefixes[path] = readable
    tool.declared[path] = declared
    tool.cut_plan[path] = list(pieces)
    tool.cut_damage[path] = set(damaged_pieces)
    return path


def note_starts(day_folder, kind):
    return [line for line in note_lines(day_folder) if line.startswith(kind)]


def assert_terms(measurement, *, recorded, kept, missing, dead_tail, sound_only):
    assert measurement.recorded_seconds == Fraction(recorded)
    assert measurement.kept_seconds == Fraction(kept)
    assert measurement.missing_seconds == Fraction(missing)
    assert measurement.dead_tail_seconds == Fraction(dead_tail)
    assert measurement.sound_only_seconds == Fraction(sound_only)


def unavailable_source_runner(tool, target, problem):
    """Wrap the fake tool to corrupt one generated source report for *target*."""
    original = tool.__call__

    def run(command):
        if "-show_entries" in command and command[-1] == str(target):
            entries = command[command.index("-show_entries") + 1]
            is_packets = "packet=" in entries
            if problem == "missing_declaration" and not is_packets:
                outcome = original(command)
                text, replaced = re.subn(
                    r"(format\|[^\n]*\bduration=)[^\s|]+",
                    r"\1N/A",
                    outcome.output,
                )
                assert replaced == 1
                return test_seam.LegacyCommandOutcome(
                    outcome.return_code, text
                )
            if problem == "unknown_final_duration" and is_packets:
                outcome = original(command)
                lines = outcome.output.splitlines()
                for index in range(len(lines) - 1, -1, -1):
                    if lines[index].startswith("packet|pts="):
                        lines[index] = re.sub(
                            r"duration=[^|]+", "duration=N/A", lines[index]
                        )
                        break
                return test_seam.LegacyCommandOutcome(
                    outcome.return_code, "\n".join(lines) + "\n"
                )
        return original(command)

    return run


# ---------------------------------------------------------------------------
# A healed gap and a proved recorder stop on different Clips
# ---------------------------------------------------------------------------

def test_a_healed_gap_and_a_proved_recorder_stop_are_recorded_apart(
    day_folder, tool, bin_folder, clock, day_checks
):
    person = day_folder / "Alif"
    person.mkdir()
    damaged = write_clip(
        person, HEALTHY_NAME, tool, frames=300, seconds=10.0
    )
    # Five of this Clip's ten declared seconds are rotten and dropped whole:
    # that five seconds is healing's Missing Time.
    damage(
        tool,
        damaged,
        readable=5.0,
        declared=10.0,
        pieces=[(150, 5.0)],
    )
    healthy = write_clip(
        person, OTHER_NAME, tool, frames=300, seconds=10.0
    )
    # Ten seconds of picture, two more seconds of recorded sound (intentionally
    # excluded), then a three-second declared end with no picture or sound: a
    # recorder stop, never Missing Time.
    tool.source_timings[str(healthy)] = {
        "duration": 15,
        "packets": [(0, 10)],
        "audio": (0, 12),
    }

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    day_file = day_folder / "Alif_20260105_230000.mp4"
    assert day_file.is_file()
    assert (bin_folder / damaged.name).is_file()
    assert (bin_folder / healthy.name).is_file()
    salvaged = note_starts(day_folder, "SALVAGED")
    assert len(salvaged) == 1
    assert "5 s of it is missing" in salvaged[0]
    assert note_starts(day_folder, "LOST") == []
    assert note_starts(day_folder, "BLACK") == []
    assert day_checks
    for call in day_checks:
        assert_terms(
            call.measurement,
            recorded=25,
            kept=15,
            missing=5,
            dead_tail=3,
            sound_only=2,
        )
        assert call.measurement.source_time_problem == ""
        assert call.verdict.passed, call.verdict.reason


def test_admitted_salvage_pieces_keep_their_own_missing_time(
    day_folder, tool, bin_folder, clock, day_checks
):
    person = day_folder / "Alif"
    person.mkdir()
    source = write_clip(
        person, HEALTHY_NAME, tool, frames=360, seconds=12.0
    )
    # Three pieces of twelve declared seconds; the middle five-second piece is
    # rotten and dropped, so the admitted salvage keeps seven and misses five.
    damage(
        tool,
        source,
        readable=12.0,
        declared=12.0,
        pieces=[(150, 5.0), (150, 5.0), (60, 2.0)],
        damaged_pieces={1},
    )

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert result.summary.merged == 1
    assert (day_folder / "Alif_20260105_230000.mp4").is_file()
    salvaged = note_starts(day_folder, "SALVAGED")
    assert len(salvaged) == 1 and "5 s of it is missing" in salvaged[0]
    assert day_checks
    for call in day_checks:
        assert_terms(
            call.measurement,
            recorded=12,
            kept=7,
            missing=5,
            dead_tail=0,
            sound_only=0,
        )
        assert call.measurement.source_time_problem == ""
        assert call.verdict.passed, call.verdict.reason


# ---------------------------------------------------------------------------
# Picture Rescue, Empty Clips, rebuilt Clips and settled days
# ---------------------------------------------------------------------------

def write_voice_clip(folder, name, tool, *, seconds=10.0, peak_db=-20.0):
    path = write_clip(folder, name, tool, frames=0, seconds=seconds)
    tool.pictureless.add(str(path))
    tool.peaks[str(path)] = peak_db
    return path


def test_a_pictureless_clip_with_real_sound_is_omitted_and_kept(
    day_folder, tool, bin_folder, clock, day_checks
):
    # Windows picture-first: the audio-only MP4 is broken. No output is built,
    # its Original goes to the recycle bin, and no time is reported missing
    # because no recorded picture is proved lost.
    person = day_folder / "Alif"
    person.mkdir()
    voice = write_voice_clip(
        person, "Alif_260105_231500.mp4", tool, seconds=10.0
    )

    engine = make_engine(day_folder, tool, bin_folder, clock)
    result = engine.run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert not (day_folder / "Alif_20260105_231500.mp4").exists()
    assert not voice.exists()
    assert (bin_folder / voice.name).is_file()
    assert note_starts(day_folder, "BLACK") == []
    assert len(note_starts(day_folder, cleanup_engine.NOTE_PICTURELESS)) == 1
    assert len(note_starts(day_folder, cleanup_engine.NOTE_RECYCLED)) == 1
    assert note_starts(day_folder, "LOST") == []
    assert note_starts(day_folder, "EMPTY") == []
    assert engine.ladder_steps(voice) == ("R0",)
    assert result.summary.missing_seconds == 0.0
    assert not day_checks


def test_an_empty_clip_owes_no_time_and_the_healthy_clip_is_still_measured(
    day_folder, tool, bin_folder, clock, day_checks
):
    person = day_folder / "Alif"
    person.mkdir()
    healthy = write_clip(
        person, HEALTHY_NAME, tool, frames=300, seconds=10.0
    )
    tool.source_timings[str(healthy)] = {
        "duration": 10,
        "packets": [(0, 10)],
        "audio": (0, 10),
    }
    empty = write_voice_clip(
        person, OTHER_NAME, tool, seconds=33.0, peak_db=-91.0
    )

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert (day_folder / "Alif_20260105_230000.mp4").is_file()
    assert (bin_folder / healthy.name).is_file()
    assert (bin_folder / empty.name).is_file()
    assert len(note_starts(day_folder, "EMPTY")) == 1
    assert note_starts(day_folder, "BLACK") == []
    assert day_checks
    for call in day_checks:
        assert_terms(
            call.measurement,
            recorded=10,
            kept=10,
            missing=0,
            dead_tail=0,
            sound_only=0,
        )
        assert call.measurement.source_time_problem == ""
        assert call.verdict.passed, call.verdict.reason


def test_an_index_rebuilt_clip_keeps_its_admitted_whole_treatment(
    day_folder, tool, bin_folder, clock, day_checks
):
    alif = day_folder / "Alif"
    alif.mkdir()
    broken = write_clip(
        alif, OTHER_NAME, tool, frames=360, seconds=12.0
    )
    del tool.media[str(broken)]
    tool.rebuilds[str(broken)] = (360, 12.0)
    bilal = day_folder / "Bilal"
    bilal.mkdir()
    reference = write_clip(
        bilal, "Bilal_260105_225000.mp4", tool, frames=300, seconds=10.0
    )

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert (day_folder / "Alif_20260105_233000.mp4").is_file()
    assert (day_folder / "Bilal_20260105_225000.mp4").is_file()
    rebuilt = note_starts(day_folder, "REBUILT")
    assert len(rebuilt) == 1
    assert "Alif/" + OTHER_NAME in rebuilt[0]
    assert note_starts(day_folder, "LOST") == []
    assert note_starts(day_folder, "SALVAGED") == []
    assert (bin_folder / broken.name).is_file()
    assert (bin_folder / reference.name).is_file()
    assert day_checks
    # The healthy reference is fully accounted from its own source report.
    assert any(
        call.measurement.recorded_seconds == Fraction(10)
        and call.measurement.kept_seconds == Fraction(10)
        and call.verdict.passed
        for call in day_checks
    )
    # The index-rebuilt Clip's own declaration cannot be read on a file that
    # will not open, so its aggregate is unavailable as established, not a D7
    # source-time failure.
    assert all(call.measurement.source_time_problem == "" for call in day_checks)
    assert all(call.verdict.passed for call in day_checks)


def test_a_day_of_only_lost_clips_stays_settled_without_a_day_file(
    day_folder, tool, bin_folder, clock, day_checks
):
    person = day_folder / "Alif"
    person.mkdir()
    broken = write_clip(person, OTHER_NAME, tool, frames=300, seconds=10.0)
    del tool.media[str(broken)]
    tool.rebuilds[str(broken)] = REBUILD_WRITES_NOTHING
    before = snapshot(person)

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_COMPLETE, result.reason
    assert snapshot(person) == before
    assert len(note_starts(day_folder, "LOST")) == 1
    assert result.summary.settled == 1
    assert result.summary.unfinished == ()
    assert not list(day_folder.glob("Alif_2026*.mp4"))
    assert day_checks == []


def test_a_finished_day_is_settled_on_a_second_run(
    day_folder, tool, bin_folder, clock
):
    person = day_folder / "Alif"
    person.mkdir()
    healthy = write_clip(person, HEALTHY_NAME, tool, frames=300, seconds=10.0)
    tool.source_timings[str(healthy)] = {
        "duration": 10,
        "packets": [(0, 10)],
        "audio": (0, 10),
    }
    first = make_engine(day_folder, tool, bin_folder, clock).run()
    assert first.exit_code == EXIT_COMPLETE, first.reason
    before = len(tool.commands)

    second = make_engine(day_folder, tool, bin_folder, clock).run()

    assert second.exit_code == EXIT_COMPLETE, second.reason
    assert only_reads(tool.commands[before:])
    assert not any("-show_entries" in c for c in tool.commands[before:])
    assert listed(day_folder) == [
        "Alif_20260105_230000.mp4",
        "cleanup-day.txt",
    ]
    assert len(note_starts(day_folder, "COMPLETE")) == 1


def listed(folder):
    return sorted(path.name for path in Path(folder).iterdir())


# ---------------------------------------------------------------------------
# Unusable healthy source time: no invented tail, no healing, no promotion
# ---------------------------------------------------------------------------

def configure_unusable_source(tool, healthy, problem):
    if problem == "gap":
        tool.source_timings[str(healthy)] = {
            "duration": 10,
            "packets": [(0, 4), (5, 5)],
            "audio": (0, 10),
        }
        return None
    if problem == "overlap":
        tool.source_timings[str(healthy)] = {
            "duration": 10,
            "packets": [(0, 6), (4, 6)],
            "audio": (0, 10),
        }
        return None
    return unavailable_source_runner(tool, healthy, problem)


PROBLEM_PHRASES = {
    "missing_declaration": "declared recording span",
    "unknown_final_duration": "packet report",
    "gap": "gap",
    "overlap": "overlap",
}


@pytest.mark.parametrize("problem", sorted(PROBLEM_PHRASES))
@pytest.mark.parametrize(
    "with_lost", [False, True], ids=["alone", "with-lost-clip"]
)
def test_unusable_healthy_source_time_is_not_tailed_or_healed(
    problem, with_lost, day_folder, tool, bin_folder, clock, day_checks
):
    person = day_folder / "Alif"
    person.mkdir()
    healthy = write_clip(
        person, HEALTHY_NAME, tool, frames=300, seconds=10.0
    )
    runner = configure_unusable_source(tool, healthy, problem)
    lost = None
    if with_lost:
        lost = write_clip(
            person, OTHER_NAME, tool, frames=300, seconds=10.0
        )
        del tool.media[str(lost)]
        tool.rebuilds[str(lost)] = REBUILD_WRITES_NOTHING
    healthy_bytes = healthy.read_bytes()
    engine = make_engine(
        day_folder, tool, bin_folder, clock, runner=runner
    )

    result = engine.run()

    assert result.exit_code == EXIT_STOPPED
    assert healthy.is_file() and healthy.read_bytes() == healthy_bytes
    assert not list(day_folder.glob("Alif_2026*.mp4"))
    assert not list(person.glob(cleanup_engine.TEMP_PREFIX + "*"))
    assert not list(bin_folder.iterdir())
    # Missing proof is not damage: the healthy Clip never leaves R0.
    assert engine.ladder_steps(healthy) == ("R0",)
    assert note_starts(day_folder, "SALVAGED") == []
    assert note_starts(day_folder, "REBUILT") == []
    assert note_starts(day_folder, "BLACK") == []
    if with_lost:
        assert lost.is_file()
        assert len(note_starts(day_folder, "LOST")) == 1
        assert OTHER_NAME not in str(result.summary.unfinished[0])
    assert day_checks
    for call in day_checks:
        measurement = call.measurement
        assert measurement.source_time_problem
        assert HEALTHY_RELATIVE in measurement.source_time_problem
        assert (
            PROBLEM_PHRASES[problem]
            in measurement.source_time_problem.casefold()
        )
        # An unavailable measurement is not a measured tail or a pass.
        assert measurement.recorded_seconds == Fraction(0)
        assert measurement.dead_tail_seconds == Fraction(0)
        assert measurement.sound_only_seconds == Fraction(0)
        assert not call.verdict.passed
        assert call.verdict.failed == "D7"
        assert "source time could not be verified" in call.verdict.reason
        assert "where the recorder stopped" not in call.verdict.reason
        assert "sound-only" not in call.verdict.reason


# ---------------------------------------------------------------------------
# Coverage floor stays as it was
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "thin_days, expected_exit, expected_failure",
    [
        ("keep-going", EXIT_COMPLETE, None),
        ("refuse-thin", EXIT_STOPPED, "D6"),
    ],
)
def test_recorder_stop_and_sound_only_are_outside_kept_time_and_floor(
    thin_days,
    expected_exit,
    expected_failure,
    day_folder,
    tool,
    bin_folder,
    clock,
    day_checks,
):
    person = day_folder / "Alif"
    person.mkdir()
    healthy = write_clip(
        person, HEALTHY_NAME, tool, frames=300, seconds=10.0
    )
    tool.source_timings[str(healthy)] = {
        "duration": 25,
        "packets": [(0, 10)],
        "audio": (0, 12),
    }

    result = make_engine(
        day_folder, tool, bin_folder, clock, thin_days=thin_days
    ).run()

    assert result.exit_code == expected_exit, result.reason
    assert day_checks
    for call in day_checks:
        assert_terms(
            call.measurement,
            recorded=25,
            kept=10,
            missing=0,
            dead_tail=13,
            sound_only=2,
        )
        assert call.measurement.source_time_problem == ""
    if expected_failure is None:
        assert all(call.coverage_floor == 0.0 for call in day_checks)
        assert all(call.verdict.passed for call in day_checks)
        assert (day_folder / "Alif_20260105_230000.mp4").is_file()
        assert (bin_folder / healthy.name).is_file()
    else:
        assert all(
            call.coverage_floor == cleanup_checks.COVERAGE_FLOOR
            for call in day_checks
        )
        assert all(call.verdict.failed == expected_failure for call in day_checks)
        assert "less than half" in day_checks[-1].verdict.reason
        assert not list(day_folder.glob("Alif_2026*.mp4"))
        assert healthy.is_file()


# ---------------------------------------------------------------------------
# Shared-defect reproducers kept against correct behavior
# ---------------------------------------------------------------------------

def test_a_picture_rescue_clip_does_not_hide_a_healthy_clips_time_disagreement(
    day_folder, tool, bin_folder, clock, day_checks
):
    """A direct health-read rescue must not make D7 skip a healthy Clip.

    The healthy Clip declares 8.5 seconds while its kept picture time is 10.0,
    a real D7 disagreement of 1.5 seconds. The pictureless voice Clip is a
    direct health-read rescue, which contributes its own sound and built picture.
    The healthy Clip's disagreement must still refuse the day.
    """
    person = day_folder / "Alif"
    person.mkdir()
    healthy = write_clip(
        person, HEALTHY_NAME, tool, frames=300, seconds=10.0
    )
    tool.declared[str(healthy)] = 8.5
    write_voice_clip(person, OTHER_NAME, tool, seconds=10.0, peak_db=-20.0)

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_STOPPED
    assert healthy.is_file()
    assert not list(day_folder.glob("Alif_2026*.mp4"))
    assert any(call.verdict.failed == "D7" for call in day_checks)


def test_an_internal_gap_and_overlap_that_cancel_are_still_contradictory(
    day_folder, tool, bin_folder, clock, day_checks
):
    """Two seconds of overlap and two seconds of gap are not a clean span.

    Presentation intervals are 0-4, 2-4 (overlapping) and 6-8 (leaving 4-6
    empty). Their total duration happens to equal the 0-8 span, which must not
    make the source time look usable or let a zero tail pass.
    """
    person = day_folder / "Alif"
    person.mkdir()
    healthy = write_clip(
        person, HEALTHY_NAME, tool, frames=240, seconds=8.0
    )
    tool.source_timings[str(healthy)] = {
        "duration": 8,
        "video_time_base": (1, 1),
        "packets": [(0, 4), (2, 2), (6, 2)],
        "audio": (0, 8),
    }

    result = make_engine(day_folder, tool, bin_folder, clock).run()

    assert result.exit_code == EXIT_STOPPED
    assert healthy.is_file()
    assert not list(day_folder.glob("Alif_2026*.mp4"))
    assert "source time could not be verified" in result.summary.unfinished[0]
    assert any(call.verdict.failed == "D7" for call in day_checks)
