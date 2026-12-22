"""Tests for the hand-run entry program of the Daily Cleanup.

The entry program's whole job is the command line, the log, the printed report,
and the exit code. Every question it asks of the machine is answered through the
engine's injected boundaries, so no test starts a real recording tool, touches a
real recycle bin, or writes in a real Day Folder beyond the temporary one it
made.

The engine itself is replaced where a test only wants to check what gets printed;
the filesystem and the command line stay real, because those are the parts the
entry program exists to get right.
"""
import logging
import os
import sys
from pathlib import Path

import pytest

# Add the parent directory to sys.path so we can import daily_cleanup
sys.path.insert(0, str(Path(__file__).parent.parent))

from core import test_seam
from core import cleanup_engine
import daily_cleanup
from core import index_rebuild
from core.cleanup_engine import (
    EXIT_BAD_INPUT,
    EXIT_COMPLETE,
    EXIT_STOPPED,
    DayResult,
    DaySummary,
)

def flat_shape(tool_path, path):
    """Answer one picture as the wide box, so a faked tool is enough."""
    return cleanup_engine.clip_normalizer.LANDSCAPE


DAY_FOLDER_NAME = "Clips-20260105"


@pytest.fixture(autouse=True)
def quiet_logging(tmp_path, monkeypatch):
    """Point the log at a temporary folder and start every test with no handlers.

    Without this a test would write ``cleanup.log`` beside the program and the
    second test would find logging already configured. The root logger's level
    is put back as well: the entry program lowers it to the settings' level, and
    a test that left it lowered would make another test file's log capture see
    records that file never expected.
    """
    log_path = tmp_path / "logs" / "cleanup.log"
    monkeypatch.setattr(daily_cleanup, "log_file_path", lambda: str(log_path))
    # The older hand-run tests are about the hand run's report, not the gate:
    # the force path keeps them from waiting through a real settling stretch.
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


@pytest.fixture
def day_folder(tmp_path):
    folder = tmp_path / DAY_FOLDER_NAME
    folder.mkdir()
    return folder


def ready_index_check():
    """One ready answer from the index-rebuild startup check.

    The real check starts the bundled program and decodes its output, which
    no test of the entry program may do.
    """
    return index_rebuild.ToolCheck(
        ready=True,
        found=True,
        path=index_rebuild.default_tool_path(),
        sentence=index_rebuild.READY_SENTENCE,
    )

def ready_engine(monkeypatch):
    """Make the entry program build an engine that answers "ready"."""
    class Ready:
        ready = True
        identity = "ffmpeg test build"
        encoder = None
        reason = "the recording tool 'ffmpeg' is ready."

    original = daily_cleanup.DayCleanup

    def build(*args, **kwargs):
        kwargs.setdefault("capability_probe", lambda: Ready())
        kwargs.setdefault("index_check", ready_index_check)
        kwargs.setdefault("recycle_probe", lambda: None)
        return original(*args, **kwargs)

    monkeypatch.setattr(daily_cleanup, "DayCleanup", build)


def summary(fixed=0, merged=0, recycled=0, skipped=0, screen=0, complete=True):
    return DaySummary(
        day=None,
        people=0,
        fixed=fixed,
        merged=merged,
        recycled=recycled,
        skipped=skipped,
        screen_clips=screen,
        complete=complete,
    )


class TestBadInput:
    """Code 2 means the command line never described a Day Folder."""

    def test_no_folder_is_bad_input(self):
        assert daily_cleanup.main([]) == EXIT_BAD_INPUT

    def test_a_path_that_is_not_a_folder_is_bad_input(self, tmp_path):
        missing = tmp_path / DAY_FOLDER_NAME
        assert daily_cleanup.main([str(missing)]) == EXIT_BAD_INPUT

    def test_a_folder_without_a_date_is_bad_input(self, tmp_path):
        folder = tmp_path / "not-a-day"
        folder.mkdir()
        assert daily_cleanup.main([str(folder)]) == EXIT_BAD_INPUT

    def test_an_unknown_switch_is_bad_input(self):
        with pytest.raises(SystemExit) as stopped:
            daily_cleanup.main(["--nonsense"])
        assert stopped.value.code == EXIT_BAD_INPUT

    def test_a_bad_check_path_is_bad_input(self, tmp_path):
        missing = tmp_path / DAY_FOLDER_NAME
        assert daily_cleanup.main(["--check", str(missing)]) == EXIT_BAD_INPUT


class TestCheckSwitch:
    """``--check`` answers readiness and changes nothing."""

    def test_the_check_switch_has_a_long_and_a_short_form(self):
        assert daily_cleanup.CHECK_SWITCH == "--check-cleanup"
        assert daily_cleanup.CHECK_SWITCH_SHORT == "--check"

    def test_the_check_switch_answers_under_either_name(self, day_folder, monkeypatch):
        ready_engine(monkeypatch)
        assert daily_cleanup.main(["--check-cleanup", str(day_folder)]) == EXIT_COMPLETE
        assert daily_cleanup.main(["--check", str(day_folder)]) == EXIT_COMPLETE

    def test_a_ready_machine_ends_with_code_zero(self, day_folder, monkeypatch):
        ready_engine(monkeypatch)
        before = sorted(day_folder.iterdir())
        assert daily_cleanup.main(["--check", str(day_folder)]) == EXIT_COMPLETE
        assert sorted(day_folder.iterdir()) == before

    def test_a_missing_tool_ends_with_code_one(self, day_folder, monkeypatch):
        class NotReady:
            ready = False
            identity = ""
            encoder = None
            reason = "the recording tool 'ffmpeg' could not be started."

        original = daily_cleanup.DayCleanup

        def build(*args, **kwargs):
            kwargs.setdefault("capability_probe", lambda: NotReady())
            kwargs.setdefault("index_check", ready_index_check)
            kwargs.setdefault("recycle_probe", lambda: None)
            return original(*args, **kwargs)

        monkeypatch.setattr(daily_cleanup, "DayCleanup", build)
        assert daily_cleanup.main(["--check", str(day_folder)]) == EXIT_STOPPED

    def test_the_check_with_no_folder_still_answers(self, monkeypatch):
        ready_engine(monkeypatch)
        assert daily_cleanup.main(["--check"]) == EXIT_COMPLETE

    def test_the_check_prints_the_index_rebuild_line(
        self, day_folder, monkeypatch, capsys
    ):
        # The operator reads four questions: the recording tool, the index-rebuild
        # program, the recycle helper and write access.
        ready_engine(monkeypatch)

        assert daily_cleanup.main(["--check", str(day_folder)]) == EXIT_COMPLETE

        captured = capsys.readouterr()
        printed = captured.out + captured.err
        assert (
            "Index rebuild tool: ready. It rebuilt a test Clip from its test "
            "reference." in printed
        )

    def test_a_check_that_cannot_rebuild_refuses_the_run(
        self, day_folder, monkeypatch
    ):
        class Ready:
            ready = True
            identity = "ffmpeg test build"
            encoder = None
            reason = "the recording tool 'ffmpeg' is ready."

        class CannotRebuild:
            ready = False
            found = True
            path = index_rebuild.default_tool_path()
            sentence = index_rebuild.CANNOT_REBUILD_SENTENCE

            def line(self):
                return self.sentence

        original = daily_cleanup.DayCleanup

        def build(*args, **kwargs):
            kwargs.setdefault("capability_probe", lambda: Ready())
            kwargs.setdefault("index_check", lambda: CannotRebuild())
            kwargs.setdefault("recycle_probe", lambda: None)
            return original(*args, **kwargs)

        monkeypatch.setattr(daily_cleanup, "DayCleanup", build)
        person = day_folder / "Alif"
        person.mkdir()
        clip = person / "Alif_260105_231500.mp4"
        clip.write_bytes(b"clip bytes")

        assert daily_cleanup.main(["--check", str(day_folder)]) == EXIT_STOPPED
        assert daily_cleanup.main([str(day_folder)]) == EXIT_STOPPED
        assert clip.is_file()
        assert not (day_folder / cleanup_engine.DAY_NOTE_NAME).exists()

    def test_the_check_does_not_clean_a_finished_day(self, day_folder, monkeypatch):
        ready_engine(monkeypatch)
        person = day_folder / "Alif"
        person.mkdir()
        clip = person / "Alif_260105_231500.mp4"
        clip.write_bytes(b"clip bytes")

        assert daily_cleanup.main(["--check", str(day_folder)]) == EXIT_COMPLETE
        assert clip.is_file()
        assert not (day_folder / cleanup_engine.DAY_NOTE_NAME).exists()


class TestEncoderSwitch:
    """``--encoder`` pins one encoder and never falls back to another."""

    def test_unknown_encoder_is_bad_input(self, day_folder, capsys):
        assert (
            daily_cleanup.main(["--encoder", "not_an_encoder", str(day_folder)])
            == EXIT_BAD_INPUT
        )
        printed = capsys.readouterr().out + capsys.readouterr().err
        assert "Unknown encoder 'not_an_encoder'" in printed
        assert "libx264" in printed

    def test_the_chosen_encoder_reaches_the_hand_run(self, day_folder, monkeypatch):
        seen = {}

        class Recorder:
            def __init__(self, *args, **kwargs):
                seen.update(kwargs)

            def run(self):
                return DayResult(exit_code=EXIT_COMPLETE, summary=None)

        monkeypatch.setattr(daily_cleanup, "DayCleanup", Recorder)
        monkeypatch.setattr(daily_cleanup, "configure_logging", lambda *a, **k: None)

        assert (
            daily_cleanup.main(["--encoder", "libx264", str(day_folder)])
            == EXIT_COMPLETE
        )
        assert seen["requested_encoder"] == "libx264"

    def test_the_chosen_encoder_reaches_the_check(self, day_folder, monkeypatch):
        seen = {}

        class Ready:
            ready = True
            identity = "ffmpeg test build"
            encoder = None
            reason = "the recording tool 'ffmpeg' is ready."

        original = daily_cleanup.DayCleanup

        def build(*args, **kwargs):
            seen.update(kwargs)
            kwargs.setdefault("capability_probe", lambda: Ready())
            kwargs.setdefault("index_check", ready_index_check)
            kwargs.setdefault("recycle_probe", lambda: None)
            return original(*args, **kwargs)

        monkeypatch.setattr(daily_cleanup, "DayCleanup", build)
        assert (
            daily_cleanup.main(
                ["--check", "--encoder", "h264_nvenc", str(day_folder)]
            )
            == EXIT_COMPLETE
        )
        assert seen["requested_encoder"] == "h264_nvenc"

    def test_an_unavailable_encoder_stops_the_check_and_touches_nothing(
        self, day_folder, monkeypatch, capsys
    ):
        from core import clip_normalizer

        def refuse(*args, **kwargs):
            raise clip_normalizer.NoEncoderAvailable(
                "The encoder 'hevc_qsv' is not available on this machine: it "
                "failed its trial with 3 frames."
            )

        monkeypatch.setattr(clip_normalizer, "choose_encoder", refuse)
        original = daily_cleanup.DayCleanup

        def build(*args, **kwargs):
            kwargs.setdefault("index_check", ready_index_check)
            kwargs.setdefault("recycle_probe", lambda: None)
            return original(*args, **kwargs)

        monkeypatch.setattr(daily_cleanup, "DayCleanup", build)
        person = day_folder / "Alif"
        person.mkdir()
        clip = person / "Alif_260105_231500.mp4"
        clip.write_bytes(b"clip bytes")
        before = sorted(day_folder.rglob("*"))

        assert (
            daily_cleanup.main(
                ["--check", "--encoder", "hevc_qsv", str(day_folder)]
            )
            == EXIT_STOPPED
        )
        printed = capsys.readouterr().out + capsys.readouterr().err
        assert "hevc_qsv" in printed
        assert sorted(day_folder.rglob("*")) == before


class TestHandRun:
    """A real run prints the summary, the screen-Clip count, and the ending."""

    def test_the_five_cleanup_switches_come_from_the_settings_object(
        self, day_folder, monkeypatch
    ):
        monkeypatch.setenv("CLEANUP_EMPTY_CLIPS", "keep")
        monkeypatch.setenv("CLEANUP_THIN_DAYS", "refuse-thin")
        monkeypatch.setenv("CLEANUP_PICTURELESS_DAY_FILE", "sound-only")
        monkeypatch.setenv("CLEANUP_STRAY_DAY_FILE", "park-and-rebuild")
        monkeypatch.setenv("CLEANUP_LEFTOVER_ORIGINALS", "report-only")
        seen = {}

        class Recorder:
            def __init__(self, *args, **kwargs):
                seen.update(kwargs)

            def run(self):
                return DayResult(exit_code=EXIT_COMPLETE, summary=None)

        monkeypatch.setattr(daily_cleanup, "DayCleanup", Recorder)
        monkeypatch.setattr(daily_cleanup, "configure_logging", lambda *a, **k: None)

        assert daily_cleanup.run_hand_run(str(day_folder)) == EXIT_COMPLETE
        assert seen["empty_clips"] == "keep"
        assert seen["thin_days"] == "refuse-thin"
        assert seen["pictureless_day_file"] == "sound-only"
        assert seen["stray_day_file"] == "park-and-rebuild"
        assert seen["leftover_originals"] == "report-only"

    def test_a_complete_day_ends_with_code_zero(self, day_folder, monkeypatch, capsys):
        ready_engine(monkeypatch)

        def fake_run(self):
            return DayResult(
                exit_code=EXIT_COMPLETE,
                summary=summary(fixed=1, recycled=1),
            )

        monkeypatch.setattr(cleanup_engine.DayCleanup, "run", fake_run)
        assert daily_cleanup.main([str(day_folder)]) == EXIT_COMPLETE

        captured = capsys.readouterr()
        printed = captured.out + captured.err
        assert "Day summary" in printed
        assert "Day complete:   yes" in printed
        assert "screen Clips left untouched: 0" in printed
        assert "Day complete:   yes." in printed

    def test_a_stopped_day_ends_with_code_one(self, day_folder, monkeypatch, capsys):
        ready_engine(monkeypatch)

        def fake_run(self):
            return DayResult(
                exit_code=EXIT_STOPPED,
                summary=summary(complete=False),
                reason="a file in the day is still growing",
            )

        monkeypatch.setattr(cleanup_engine.DayCleanup, "run", fake_run)
        assert daily_cleanup.main([str(day_folder)]) == EXIT_STOPPED
        printed = capsys.readouterr().out
        assert "Day complete:   NO" in printed
        assert "a file in the day is still growing" in printed

    def test_the_screen_clip_count_is_one_line(self, day_folder, monkeypatch, capsys):
        ready_engine(monkeypatch)

        def fake_run(self):
            return DayResult(
                exit_code=EXIT_COMPLETE,
                summary=summary(screen=3),
            )

        monkeypatch.setattr(cleanup_engine.DayCleanup, "run", fake_run)
        daily_cleanup.main([str(day_folder)])

        captured = capsys.readouterr()
        printed = captured.out + captured.err
        assert printed.count("screen Clips left untouched: 3") == 1

    def test_no_per_file_screen_line_is_ever_printed(
        self, day_folder, monkeypatch, capsys
    ):
        # A person and three screen Clips, through the real engine. The console
        # must mention the screen Clips once, as a count, and name none of them.
        monkeypatch.setenv("STREAMS_DISK_WARN_GB", "0.002")
        monkeypatch.setenv("STREAMS_DISK_STOP_GB", "0.001")
        person = day_folder / "Alif"
        person.mkdir()
        (person / "Alif_260105_231500.mp4").write_bytes(b"clip bytes")
        for name in ("20260105_230000.mp4", "20260105_231000.mp4", "20260105_232000.mp4"):
            (day_folder / name).write_bytes(b"screen clip")

        class Ready:
            ready = True
            identity = "ffmpeg test build"
            encoder = None
            reason = "the recording tool 'ffmpeg' is ready."

        class Tool:
            def __call__(self, command):
                command = list(command)
                if "-progress" in command:
                    return test_seam.LegacyCommandOutcome(
                        0, "frame=300\nout_time_us=10000000\n"
                    )
                if "-show_entries" in command:
                    if "packet=" in command[command.index("-show_entries") + 1]:
                        return test_seam.LegacyCommandOutcome(
                            0, "packet|pts=0|duration=10000000\n"
                        )
                    return test_seam.LegacyCommandOutcome(
                        0,
                        "stream|index=0|codec_type=video|time_base=1/1000000|"
                        "start_pts=0|start_time=0.000000|duration_ts=10000000|"
                        "duration=10.000000\n"
                        "stream|index=1|codec_type=audio|time_base=1/1000000|"
                        "start_pts=0|start_time=0.000000|duration_ts=10000000|"
                        "duration=10.000000\n"
                        "format|start_time=0.000000|duration=10.000000\n",
                    )
                # A read that writes nothing ends its command with the null
                # sink; only a real output path is a file this fake writes.
                if command[-1] != "-":
                    Path(command[-1]).write_bytes(b"fixed")
                return test_seam.LegacyCommandOutcome(0, "")

        original = daily_cleanup.DayCleanup

        def build(*args, **kwargs):
            kwargs["runner"] = Tool()
            # The picture's size comes from the same reading every run uses;
            # with the tool faked, every picture is the wide box so no test
            # starts the video tool for its own bytes.
            kwargs.setdefault("shape_reader", flat_shape)
            kwargs.setdefault("capability_probe", lambda: Ready())
            kwargs.setdefault("index_check", ready_index_check)
            kwargs.setdefault("recycle", lambda path: os.remove(path))
            kwargs.setdefault("recycle_probe", lambda: None)
            kwargs.setdefault("growth_check_seconds", 0.0)
            return original(*args, **kwargs)

        monkeypatch.setattr(daily_cleanup, "DayCleanup", build)
        assert daily_cleanup.main([str(day_folder)]) == EXIT_COMPLETE

        printed = capsys.readouterr().out
        assert printed.count("screen Clips left untouched: 3") == 1
        for name in ("20260105_230000.mp4", "20260105_231000.mp4", "20260105_232000.mp4"):
            assert name not in printed

    def test_the_report_states_the_accepted_limit(self, day_folder, monkeypatch, capsys):
        ready_engine(monkeypatch)

        def fake_run(self):
            return DayResult(exit_code=EXIT_COMPLETE, summary=summary())

        monkeypatch.setattr(cleanup_engine.DayCleanup, "run", fake_run)
        daily_cleanup.main([str(day_folder)])

        printed = capsys.readouterr().out
        assert "A Clip always ends where the recorder died" in printed
        assert "nothing after that moment exists" in printed

    def test_the_run_report_matches_the_note_wording(
        self, day_folder, monkeypatch, capsys
    ):
        ready_engine(monkeypatch)

        def fake_run(self):
            return DayResult(
                exit_code=EXIT_COMPLETE,
                summary=summary(fixed=2, merged=0, recycled=2, screen=1),
            )

        monkeypatch.setattr(cleanup_engine.DayCleanup, "run", fake_run)
        daily_cleanup.main([str(day_folder)])

        captured = capsys.readouterr()
        printed = captured.out + captured.err
        # The console renders the same sentences the note's summary block holds,
        # not the machine-readable payload line.
        for line in summary(fixed=2, merged=0, recycled=2, screen=1).report_lines():
            assert line in printed
        # And nothing on the console is a line the note does not also carry.
        assert "=" not in printed.split("Day summary", 1)[0]

    def test_an_unfinished_person_is_printed_once(
        self, day_folder, monkeypatch, capsys
    ):
        # The summary block already carries one Unfinished line per person. A
        # message saying the same thing would print the person twice on screen.
        ready_engine(monkeypatch)
        summary_of_the_day = DaySummary(
            day=None,
            people=2,
            fixed=1,
            merged=0,
            recycled=1,
            skipped=0,
            screen_clips=0,
            complete=False,
            stopped="A_Life was left unfinished",
            unfinished=("A_Life: its sound could not be decoded",),
        )

        def fake_run(self):
            return DayResult(
                exit_code=EXIT_STOPPED,
                summary=summary_of_the_day,
                reason="A_Life was left unfinished",
            )

        monkeypatch.setattr(cleanup_engine.DayCleanup, "run", fake_run)
        daily_cleanup.main([str(day_folder)])

        captured = capsys.readouterr()
        printed = captured.out + captured.err
        assert printed.count("its sound could not be decoded") == 1
        assert "Unfinished:     A_Life: its sound could not be decoded" in printed

    def test_the_ready_machine_with_a_real_engine_cleans_the_day(
        self, day_folder, monkeypatch
    ):
        """One full run through the entry program, with only the tool faked."""
        # The entry program reads the disk levels from the settings; pin them
        # small so this test never depends on how full the machine's drive is.
        monkeypatch.setenv("STREAMS_DISK_WARN_GB", "0.002")
        monkeypatch.setenv("STREAMS_DISK_STOP_GB", "0.001")
        person = day_folder / "Alif"
        person.mkdir()
        source = person / "Alif_260105_231500.mp4"
        source.write_bytes(b"clip bytes")

        class Ready:
            ready = True
            identity = "ffmpeg test build"
            encoder = None
            reason = "the recording tool 'ffmpeg' is ready."

        class Tool:
            def __call__(self, command):
                command = list(command)
                if "-progress" in command:
                    return test_seam.LegacyCommandOutcome(
                        0, "frame=300\nout_time_us=10000000\n"
                    )
                if "-show_entries" in command:
                    if "packet=" in command[command.index("-show_entries") + 1]:
                        return test_seam.LegacyCommandOutcome(
                            0, "packet|pts=0|duration=10000000\n"
                        )
                    return test_seam.LegacyCommandOutcome(
                        0,
                        "stream|index=0|codec_type=video|time_base=1/1000000|"
                        "start_pts=0|start_time=0.000000|duration_ts=10000000|"
                        "duration=10.000000\n"
                        "stream|index=1|codec_type=audio|time_base=1/1000000|"
                        "start_pts=0|start_time=0.000000|duration_ts=10000000|"
                        "duration=10.000000\n"
                        "format|start_time=0.000000|duration=10.000000\n",
                    )
                # A read that writes nothing ends its command with the null
                # sink; only a real output path is a file this fake writes.
                if command[-1] != "-":
                    Path(command[-1]).write_bytes(b"fixed")
                return test_seam.LegacyCommandOutcome(0, "")

        original = daily_cleanup.DayCleanup

        def build(*args, **kwargs):
            kwargs["runner"] = Tool()
            # The picture's size comes from the same reading every run uses;
            # with the tool faked, every picture is the wide box so no test
            # starts the video tool for its own bytes.
            kwargs.setdefault("shape_reader", flat_shape)
            kwargs.setdefault("capability_probe", lambda: Ready())
            kwargs.setdefault("index_check", ready_index_check)
            kwargs.setdefault(
                "recycle",
                lambda path: os.rmdir(path) if os.path.isdir(path) else os.remove(path),
            )
            kwargs.setdefault("recycle_probe", lambda: None)
            kwargs.setdefault("growth_check_seconds", 0.0)
            return original(*args, **kwargs)

        monkeypatch.setattr(daily_cleanup, "DayCleanup", build)
        assert daily_cleanup.main([str(day_folder)]) == EXIT_COMPLETE
        assert (day_folder / "Alif_20260105_231500.mp4").is_file()
        assert not source.exists()
        assert not person.exists()
        assert (day_folder / cleanup_engine.DAY_NOTE_NAME).is_file()

    def test_a_tight_run_prints_the_empty_the_recycle_bin_reminder(
        self, day_folder, monkeypatch, capsys
    ):
        ready_engine(monkeypatch)

        def fake_run(self):
            return DayResult(
                exit_code=EXIT_STOPPED,
                summary=DaySummary(
                    day=None,
                    people=1,
                    fixed=0,
                    merged=0,
                    recycled=0,
                    skipped=0,
                    screen_clips=0,
                    complete=False,
                    reminder=cleanup_engine.EMPTY_RECYCLE_BIN_REMINDER,
                ),
                reason="not enough room for the whole day",
            )

        monkeypatch.setattr(cleanup_engine.DayCleanup, "run", fake_run)
        assert daily_cleanup.main([str(day_folder)]) == EXIT_STOPPED

        printed = capsys.readouterr().out
        assert "Empty the Windows recycle bin" in printed
        assert "Day complete:   NO" in printed
        assert "not enough room for the whole day" in printed


class TestLogging:
    """The log rotates at the decided cap and keeps the decided number of copies."""

    def test_the_cap_and_the_kept_copies_are_the_decided_numbers(self):
        assert daily_cleanup.LOG_MAX_BYTES == 5 * 1024 * 1024
        assert daily_cleanup.LOG_BACKUP_COUNT == 5

    def test_the_log_lands_beside_the_program_unless_a_test_moves_it(self):
        assert daily_cleanup.log_file_path().endswith(daily_cleanup.LOG_FILE_NAME)

    def test_the_line_format_matches_the_other_programs(self):
        assert daily_cleanup.LOG_FORMAT == "%(asctime)s [%(levelname)s] %(message)s"

    def test_a_hand_run_writes_its_lines_to_the_log(self, day_folder, monkeypatch, tmp_path):
        log_path = tmp_path / "logs" / "cleanup.log"
        log_path.parent.mkdir(exist_ok=True)
        ready_engine(monkeypatch)

        def fake_run(self):
            return DayResult(exit_code=EXIT_COMPLETE, summary=summary())

        monkeypatch.setattr(cleanup_engine.DayCleanup, "run", fake_run)
        assert daily_cleanup.main([str(day_folder)]) == EXIT_COMPLETE

        text = log_path.read_text(encoding="utf-8")
        assert "[INFO]" in text
        assert "Day complete:   yes." in text

    def test_the_log_rotates_instead_of_growing_without_limit(self, tmp_path, monkeypatch):
        # The cap is a real number, so this test writes past it rather than
        # trusting the constant: a few lines larger than the cap must leave the
        # live file near the cap and the overflow in a kept copy.
        log_path = tmp_path / "logs" / "cleanup.log"
        monkeypatch.setattr(daily_cleanup, "log_file_path", lambda: str(log_path))
        monkeypatch.setattr(daily_cleanup, "LOG_MAX_BYTES", 4_000)
        root = logging.getLogger()
        for handler in list(root.handlers):
            handler.close()
        root.handlers = []

        daily_cleanup.configure_logging(level=logging.INFO)
        try:
            for index in range(200):
                logging.getLogger("rotation").info("x" * 200 + str(index))
        finally:
            for handler in list(root.handlers):
                handler.flush()
                handler.close()
            root.handlers = []

        assert log_path.is_file()
        assert log_path.stat().st_size <= daily_cleanup.LOG_MAX_BYTES
        kept = list((tmp_path / "logs").glob("cleanup.log.*"))
        assert kept, "rotating the log must keep at least one copy"
        assert len(kept) <= daily_cleanup.LOG_BACKUP_COUNT

    def test_a_non_latin_name_survives_the_log(self, day_folder, monkeypatch, capsys):
        # UTF-8 both ways: a Clean Name in Arabic or Cyrillic must read back.
        log_path = day_folder.parent / "logs" / "cleanup.log"

        monkeypatch.setattr(daily_cleanup, "log_file_path", lambda: str(log_path))
        ready_engine(monkeypatch)

        def fake_run(self):
            return DayResult(
                exit_code=EXIT_COMPLETE,
                summary=summary(fixed=1, recycled=1),
                messages=("Алиф and علياء finished.",),
            )

        monkeypatch.setattr(cleanup_engine.DayCleanup, "run", fake_run)
        daily_cleanup.main([str(day_folder)])

        text = log_path.read_text(encoding="utf-8")
        assert "Алиф" in text
        assert "علياء" in text
