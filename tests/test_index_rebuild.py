"""Tests for the index-rebuild program: where it lives, and how it proves itself.

The program itself (`untrunc`) ships inside this repository under `tools/untrunc/`
with its licence, its fingerprints, and a small test pair. Nothing here fetches or
installs anything: cloning the repository delivers a working rung.

Two questions are asked of it, and never a version number:

* can the program be started at all (is it where the setting says it is);
* can it rebuild the shipped test pair — the output has to open, decode with zero
  failures, and report a length within one second of the healthy test recording's.

The rebuild itself is faked here so the answers can be scripted; one test at the
bottom runs the real shipped pair through the real program, because that is the
claim this module exists to make.
"""
import hashlib
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import test_seam
from core import clip_normalizer
from core import index_rebuild

# The three lines the readiness report carries, word for word.
READY = "Index rebuild tool: ready. It rebuilt a test Clip from its test reference."
NOT_FOUND = (
    "Index rebuild tool: not ready. The program was not found at '{path}'. Set "
    "STREAMS_UNTRUNC_PATH to its location, then check again."
)
CANNOT_REBUILD = (
    "Index rebuild tool: not ready. The program could not rebuild a test Clip. "
    "Set STREAMS_UNTRUNC_PATH to a working build, then check again."
)


class FakePair:
    """The rebuild program and the recording tool, faked as one callable.

    ``writes`` says whether the rebuild produces a file at all. ``rebuilt_seconds``
    and ``rebuilt_damaged`` are what the rebuilt file turns out to hold, so a test
    can script "it ran but the result is unusable". The shipped healthy test
    recording answers ``reference_seconds`` without having to be taught, because it
    always lives in the tool folder.
    """

    def __init__(
        self,
        *,
        writes=True,
        reference_seconds=2.0,
        rebuilt_seconds=2.0,
        rebuilt_damaged=False,
        reference_damaged=False,
    ):
        self.writes = writes
        self.reference_seconds = reference_seconds
        self.rebuilt_seconds = rebuilt_seconds
        self.rebuilt_damaged = rebuilt_damaged
        self.reference_damaged = reference_damaged
        self.commands = []
        self.destinations = []
        self.facts = {}

    def learn(self, path, seconds, damaged=False):
        self.facts[str(path)] = (int(round(seconds * 30)), seconds, damaged)

    def __call__(self, command):
        command = list(command)
        self.commands.append(command)

        if "-dst" in command:
            destination = command[command.index("-dst") + 1]
            self.destinations.append(destination)
            if not self.writes:
                return test_seam.LegacyCommandOutcome(1, "no moov atom found")
            Path(destination).write_bytes(b"rebuilt picture")
            self.learn(destination, self.rebuilt_seconds, self.rebuilt_damaged)
            return test_seam.LegacyCommandOutcome(0, "Info: saving the fixed file")

        source = command[command.index("-i") + 1]
        facts = self.facts.get(source)
        if facts is None and os.path.basename(source) == (
            index_rebuild.TEST_REFERENCE_NAME
        ):
            facts = (
                int(round(self.reference_seconds * 30)),
                self.reference_seconds,
                self.reference_damaged,
            )
        if facts is None:
            return test_seam.LegacyCommandOutcome(1, "cannot open the input")
        frames, seconds, damaged = facts
        status = 69 if damaged else 0
        report = f"frame={frames}\nout_time_us={int(seconds * 1_000_000)}\n"
        if "-vn" in command:
            return test_seam.LegacyCommandOutcome(
                status, f"out_time_us={int(seconds * 1_000_000)}\nprogress=end\n"
            )
        return test_seam.LegacyCommandOutcome(status, report + "progress=end\n")


# ---------------------------------------------------------------------------
# Where the program lives
# ---------------------------------------------------------------------------

def _hash(folder, name):
    """Return the SHA-256 of the shipped file *name* inside *folder*."""
    path = os.path.join(folder, name)
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


class TestWhereTheProgramLives:
    """The default is beside the programs, never the working directory."""

    def test_the_default_is_the_tool_folder_beside_the_program(self):
        expected = os.path.join(
            index_rebuild.program_folder(), "tools", "untrunc", "untrunc.exe"
        )
        assert index_rebuild.default_tool_path() == expected
        assert index_rebuild.resolve_tool_path(None) == expected
        assert index_rebuild.resolve_tool_path("") == expected
        assert index_rebuild.resolve_tool_path("   ") == expected

    def test_the_working_directory_never_decides_the_default(self, tmp_path, monkeypatch):
        # A run started from anywhere at all still finds the bundled program.
        monkeypatch.chdir(tmp_path)
        assert index_rebuild.default_tool_path() == os.path.join(
            index_rebuild.program_folder(), "tools", "untrunc", "untrunc.exe"
        )

    def test_a_full_path_is_used_as_given(self, tmp_path):
        program = tmp_path / "untrunc.exe"
        program.write_bytes(b"a build")

        assert index_rebuild.find_tool(str(program)) == str(program)
        assert index_rebuild.find_tool(str(tmp_path / "gone.exe")) is None

    def test_a_bare_name_is_looked_up_on_the_system_path(self):
        found = index_rebuild.find_tool(
            "untrunc.exe", which=lambda name: r"C:\somewhere\untrunc.exe"
        )
        assert found == r"C:\somewhere\untrunc.exe"
        assert index_rebuild.find_tool("untrunc.exe", which=lambda name: None) is None

    def test_the_shipped_program_is_really_there(self):
        # This is the whole point of the folder: cloning delivers a working rung.
        assert os.path.isfile(index_rebuild.default_tool_path())
        for name in (
            index_rebuild.TEST_REFERENCE_NAME,
            index_rebuild.TEST_BROKEN_NAME,
            index_rebuild.LICENCE_NAME,
            index_rebuild.SOURCE_NAME,
        ):
            assert (Path(index_rebuild.program_folder()) / "tools" / "untrunc" / name).is_file()

    def test_a_bare_name_is_never_read_as_off(self):
        # There is no switch for this rung: an empty value means the default.
        assert index_rebuild.resolve_tool_path("ffmpeg") == "ffmpeg"
        assert index_rebuild.resolve_tool_path("") != "off"


# ---------------------------------------------------------------------------
# The two questions
# ---------------------------------------------------------------------------

class TestTheStartupCheck:
    """A real short job, never a version number."""

    def test_a_working_build_answers_ready(self):
        tool = FakePair()

        check = index_rebuild.check_test_pair(runner=tool, video_tool="ffmpeg")

        assert check.ready is True
        assert check.line() == READY

    def test_the_command_rebuilds_the_shipped_pair_and_asks_no_version(self):
        tool = FakePair()

        index_rebuild.check_test_pair(runner=tool, video_tool="ffmpeg")

        rebuilds = [command for command in tool.commands if "-dst" in command]
        assert len(rebuilds) == 1
        command = rebuilds[0]
        assert command[command.index("-n")] == "-n"
        assert command[-2].endswith(index_rebuild.TEST_REFERENCE_NAME)
        assert command[-1].endswith(index_rebuild.TEST_BROKEN_NAME)
        for command in tool.commands:
            assert "-V" not in command
            assert "--version" not in command

    def test_a_program_that_is_not_there_names_its_path(self, tmp_path):
        missing = str(tmp_path / "untrunc.exe")

        check = index_rebuild.check_test_pair(missing, runner=FakePair())

        assert check.ready is False
        assert check.found is False
        assert check.line() == NOT_FOUND.format(path=missing)

    def test_an_absent_setting_names_the_bundled_path(self):
        check = index_rebuild.check_test_pair(
            "", runner=FakePair(writes=False)
        )

        assert check.found is True
        assert check.line() == CANNOT_REBUILD
        assert check.path == index_rebuild.default_tool_path()

    def test_a_program_that_writes_nothing_is_not_ready(self):
        check = index_rebuild.check_test_pair(
            runner=FakePair(writes=False), video_tool="ffmpeg"
        )

        assert check.ready is False
        assert check.line() == CANNOT_REBUILD

    def test_a_rebuilt_file_that_does_not_decode_is_not_ready(self):
        check = index_rebuild.check_test_pair(
            runner=FakePair(rebuilt_damaged=True), video_tool="ffmpeg"
        )

        assert check.ready is False
        assert check.line() == CANNOT_REBUILD

    def test_a_rebuilt_file_of_the_wrong_length_is_not_ready(self):
        # Ten seconds out of a two-second reference is not "the same clip rebuilt".
        check = index_rebuild.check_test_pair(
            runner=FakePair(rebuilt_seconds=10.0), video_tool="ffmpeg"
        )

        assert check.ready is False
        assert check.line() == CANNOT_REBUILD

    def test_a_rebuilt_file_within_one_second_is_ready(self):
        check = index_rebuild.check_test_pair(
            runner=FakePair(rebuilt_seconds=2.4), video_tool="ffmpeg"
        )

        assert check.ready is True

    def test_it_writes_in_the_system_temporary_folder_and_removes_its_output(self):
        tool = FakePair()
        pair = {
            name: _hash(index_rebuild.tool_folder(), name)
            for name in (
                index_rebuild.TEST_REFERENCE_NAME,
                index_rebuild.TEST_BROKEN_NAME,
            )
        }

        index_rebuild.check_test_pair(runner=tool, video_tool="ffmpeg")

        assert tool.destinations, "the check must really run a rebuild"
        for destination in tool.destinations:
            assert os.path.dirname(destination).startswith(tempfile.gettempdir())
            assert not os.path.exists(destination)
            assert not os.path.isdir(os.path.dirname(destination))
        # Nothing in the shipped folder changed: the pair was copied in, so a
        # program that wrote beside its input could not touch the repository.
        pair_after = {
            name: _hash(index_rebuild.tool_folder(), name)
            for name in pair
        }
        assert pair_after == pair

    def test_a_given_work_folder_is_used_and_left_empty(self, tmp_path):
        folder = tmp_path / "check"
        tool = FakePair()

        index_rebuild.check_test_pair(
            runner=tool, video_tool="ffmpeg", work_dir=str(folder)
        )

        assert os.path.dirname(tool.destinations[0]) == str(folder)
        assert list(folder.iterdir()) == []

    def test_a_given_work_folder_keeps_a_file_it_did_not_write(self, tmp_path):
        # A caller's folder is not the check's to empty: it removes only what it
        # copied or rebuilt, so a stale output left by a caller is that caller's
        # problem and never a file this check deletes.
        folder = tmp_path / "check"
        folder.mkdir()
        stranger = folder / "someone-elses.txt"
        stranger.write_text("keep me", encoding="utf-8")
        tool = FakePair()

        index_rebuild.check_test_pair(
            runner=tool, video_tool="ffmpeg", work_dir=str(folder)
        )

        assert stranger.read_text(encoding="utf-8") == "keep me"
        assert sorted(path.name for path in folder.iterdir()) == [
            "someone-elses.txt"
        ]

    def test_a_program_that_cannot_be_started_is_not_ready(self):
        def refuses(command):
            raise OSError("the program could not be started")

        check = index_rebuild.check_test_pair(runner=refuses, video_tool="ffmpeg")

        assert check.found is True
        assert check.ready is False
        assert check.line() == CANNOT_REBUILD


# ---------------------------------------------------------------------------
# One rebuild, as the ladder asks for it
# ---------------------------------------------------------------------------

class TestOneRebuild:
    """The ladder's own call: did it start, and did it leave a file behind?"""

    def test_a_working_build_writes_the_file_it_was_told_to(self, tmp_path):
        reference = tmp_path / "healthy.mp4"
        broken = tmp_path / "broken.mp4"
        reference.write_bytes(b"healthy bytes")
        broken.write_bytes(b"broken bytes")
        output = tmp_path / "fixed.mp4"
        tool = FakePair()

        attempt = index_rebuild.rebuild(
            str(reference),
            str(broken),
            str(output),
            tool_path=sys.executable,
            runner=tool,
        )

        assert attempt.started is True
        assert attempt.wrote is True
        assert output.is_file()
        command = [c for c in tool.commands if "-dst" in c][0]
        assert command[command.index("-dst") + 1] == str(output)

    def test_a_program_that_cannot_be_started_at_all_says_so(self, tmp_path):
        def refuses(command):
            raise OSError("the program vanished")

        attempt = index_rebuild.rebuild(
            "healthy.mp4",
            "broken.mp4",
            str(tmp_path / "fixed.mp4"),
            tool_path=sys.executable,
            runner=refuses,
        )

        assert attempt.started is False
        assert attempt.wrote is False

    def test_a_program_that_is_no_longer_there_says_so(self, tmp_path):
        attempt = index_rebuild.rebuild(
            "healthy.mp4",
            "broken.mp4",
            str(tmp_path / "fixed.mp4"),
            tool_path=str(tmp_path / "gone.exe"),
            runner=FakePair(),
        )

        assert attempt.started is False

    def test_a_program_that_runs_but_writes_nothing_is_a_failed_rung(self, tmp_path):
        attempt = index_rebuild.rebuild(
            "healthy.mp4",
            "broken.mp4",
            str(tmp_path / "fixed.mp4"),
            tool_path=sys.executable,
            runner=FakePair(writes=False),
        )

        assert attempt.started is True
        assert attempt.wrote is False


# ---------------------------------------------------------------------------
# The real shipped pair, through the real program
# ---------------------------------------------------------------------------

needs_the_shipped_program = pytest.mark.skipif(
    not os.path.isfile(index_rebuild.default_tool_path()),
    reason="the bundled index-rebuild program is not in this checkout",
)
needs_the_real_tool = pytest.mark.skipif(
    shutil.which("ffmpeg") is None,
    reason="ffmpeg is not on this machine's PATH",
)


@needs_the_shipped_program
@needs_the_real_tool
def test_the_shipped_pair_really_rebuilds():
    # The one honest proof: the bundled program rebuilds the bundled pair, and the
    # result opens, decodes cleanly and holds the reference's own length.
    check = index_rebuild.check_test_pair()

    assert check.ready is True, check.line()
    assert check.line() == READY
