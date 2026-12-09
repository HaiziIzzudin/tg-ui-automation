"""Tests for the size move's decision core.

Four plain pieces the size move is built from, each tested on its own with no
screen, no cycle and no real tool:

    * ``parse_screen_modes`` — the size tool's full printed list into rows
      (width, height, refresh rate, bit depth, a rotation marker, the marked
      current row);
    * ``choose_screen_mode`` — the choice rule: same width and height, no
      rotation marker, 32-bit wins, then the highest refresh rate;
    * ``judge_screen_mode_answer`` — accepted / refused / unreadable from the
      tool's own words, colour escapes stripped first;
    * ``screen_mode_command`` — the argument list for one size call.

Plus one test of the real tool call itself: the captured text and the exit
code come back together, and a non-zero code is read, never raised on.

The mode list text below is the format the tool really prints, from the live
probe in the wayfinder evidence (``04-reliability/evidence/03-screen-fix-probe``).
"""
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from main import (
    SCREEN_MODE_ACCEPTED,
    SCREEN_MODE_REFUSED,
    SCREEN_MODE_UNREADABLE,
    choose_screen_mode,
    judge_screen_mode_answer,
    parse_screen_modes,
    screen_mode_command,
    set_screen_size,
)


# ---------------------------------------------------------------------------
# 1. The mode-list parser
# ---------------------------------------------------------------------------

# The tool's real list, as captured on the probe machine: a monitor header,
# rows at several sizes, the current row marked with `*`, and one 16-bit row
# so the depth rule has something to beat.
REAL_LIST = """\
MONITOR 1: Generic PnP Monitor *
  1920 x 1200, 60hz, 32bit
  1920 x 1200, 165hz, 32bit *
  1920 x 1080, 60hz, 32bit
  1280 x 720, 60hz, 16bit
"""

# The same list read while the screen is sideways: every row carries the
# rotation marker and the sizes are swapped.
ROTATED_LIST = """\
MONITOR 1: Generic PnP Monitor *
  1200 x 1920, 60hz, 32bit, Rotate90
  1200 x 1920, 165hz, 32bit, Rotate90 *
"""


class TestModeListParser:
    """The printed list becomes rows; junk becomes nothing, never an error."""

    def test_it_reads_every_mode_row(self):
        modes = parse_screen_modes(REAL_LIST)

        assert len(modes) == 4

    def test_a_row_carries_size_rate_depth_and_no_marker(self):
        modes = parse_screen_modes(REAL_LIST)

        first = modes[0]
        assert first.width == 1920
        assert first.height == 1200
        assert first.refresh_rate == 60
        assert first.bit_depth == 32
        assert first.rotated is False
        assert first.current is False

    def test_the_current_row_is_marked(self):
        modes = parse_screen_modes(REAL_LIST)

        current = [m for m in modes if m.current]
        assert len(current) == 1
        assert current[0].refresh_rate == 165

    def test_a_row_carries_its_rotation_marker(self):
        modes = parse_screen_modes(ROTATED_LIST)

        assert [m.rotated for m in modes] == [True, True]
        assert modes[0].width == 1200
        assert modes[0].height == 1920

    def test_it_strips_console_colour_from_a_row(self):
        text = "\x1b[32m  1920 x 1200, 165hz, 32bit *\x1b[0m\n"

        modes = parse_screen_modes(text)

        assert len(modes) == 1
        assert modes[0].refresh_rate == 165
        assert modes[0].current is True

    def test_it_tolerates_spacing_variants(self):
        text = (
            "1920x1200,60hz,32bit\n"
            "1920 X 1080 ,  75 HZ ,  32 BIT\n"
            "  2560 x 1440,   144hz,   32bit   \n"
        )

        modes = parse_screen_modes(text)

        assert [(m.width, m.height, m.refresh_rate, m.bit_depth) for m in modes] == [
            (1920, 1200, 60, 32),
            (1920, 1080, 75, 32),
            (2560, 1440, 144, 32),
        ]

    def test_a_monitor_header_is_not_a_row(self):
        # The header carries the mark and a number, and must still be ignored.
        modes = parse_screen_modes("1 Generic PnP Monitor * (Main)\n 1200 x 1600\n")

        assert modes == []

    def test_garbage_gives_no_rows(self):
        for text in ("", "   ", "no modes here", "\x1b[31m\x1b[0m", "62 modes"):
            assert parse_screen_modes(text) == [], f"text: {text!r}"

    def test_nothing_at_all_gives_no_rows(self):
        assert parse_screen_modes(None) == []


# ---------------------------------------------------------------------------
# 2. The mode chooser
# ---------------------------------------------------------------------------

def _mode(width, height, rate, depth=32, rotated=False):
    """One parsed row, built without going through the parser."""
    from main import ScreenMode

    return ScreenMode(
        width=width,
        height=height,
        refresh_rate=rate,
        bit_depth=depth,
        rotated=rotated,
        current=False,
    )


class TestModeChooser:
    """Only the configured size, no rotation marker; 32-bit, then fastest."""

    def test_the_fastest_32_bit_mode_wins(self):
        modes = [_mode(1920, 1200, 60), _mode(1920, 1200, 165)]

        chosen = choose_screen_mode(modes, 1920, 1200)

        assert chosen is not None
        assert chosen.refresh_rate == 165
        assert chosen.bit_depth == 32

    def test_a_deeper_depth_wins_over_a_faster_rate(self):
        # 60 and 120 at 32-bit, plus a tempting 165 at 16-bit.
        modes = [
            _mode(1920, 1200, 60),
            _mode(1920, 1200, 120),
            _mode(1920, 1200, 165, depth=16),
        ]

        chosen = choose_screen_mode(modes, 1920, 1200)

        assert chosen.refresh_rate == 120
        assert chosen.bit_depth == 32

    def test_only_rotated_rows_at_the_size_gives_nothing(self):
        modes = [
            _mode(1200, 1920, 60, rotated=True),
            _mode(1200, 1920, 165, rotated=True),
        ]

        assert choose_screen_mode(modes, 1200, 1920) is None

    def test_other_sizes_do_not_take_part(self):
        modes = [
            _mode(1920, 1080, 165),
            _mode(2560, 1440, 144),
        ]

        assert choose_screen_mode(modes, 1920, 1200) is None

    def test_one_unrotated_row_at_the_size_is_enough(self):
        modes = [
            _mode(1920, 1200, 60),
            _mode(1920, 1200, 165, rotated=True),
        ]

        chosen = choose_screen_mode(modes, 1920, 1200)

        assert chosen.refresh_rate == 60

    def test_no_rows_gives_nothing(self):
        assert choose_screen_mode([], 1920, 1200) is None


# ---------------------------------------------------------------------------
# 3. The answer reader
# ---------------------------------------------------------------------------


class TestAnswerReader:
    """Exactly three verdicts; console colour can never change one."""

    def test_the_success_sentence_is_accepted(self):
        text = (
            "Switched Display Mode on Monitor 'Generic PnP Monitor' to: "
            "1920 x 1200, 165hz, 32bit\n"
        )

        assert judge_screen_mode_answer(text) == SCREEN_MODE_ACCEPTED

    def test_a_coloured_success_sentence_is_still_accepted(self):
        text = "\x1b[32mSwitched Display Mode on Monitor 'Generic PnP Monitor'\x1b[0m\n"

        assert judge_screen_mode_answer(text) == SCREEN_MODE_ACCEPTED

    def test_the_matching_mode_refusal_is_refused(self):
        text = (
            "Couldn't find a matching Display Mode.\n"
            " 1 Generic PnP Monitor * (Main)\n"
            " 1200 x 1920 *\n"
        )

        assert judge_screen_mode_answer(text) == SCREEN_MODE_REFUSED

    def test_the_unable_to_set_refusal_is_refused(self):
        assert judge_screen_mode_answer("Unable to set Display Mode\n") == (
            SCREEN_MODE_REFUSED
        )

    def test_a_coloured_refusal_is_still_refused(self):
        text = "\x1b[31mCouldn't find a matching Display Mode.\x1b[0m\n"

        assert judge_screen_mode_answer(text) == SCREEN_MODE_REFUSED

    def test_anything_else_is_unreadable(self):
        for text in ("", "   ", "Done.\n", " 1 Generic PnP Monitor * (Main)\n"):
            assert judge_screen_mode_answer(text) == SCREEN_MODE_UNREADABLE

    def test_nothing_at_all_is_unreadable(self):
        assert judge_screen_mode_answer(None) == SCREEN_MODE_UNREADABLE


# ---------------------------------------------------------------------------
# 4. The command builder
# ---------------------------------------------------------------------------


class TestCommandBuilder:
    """One size call as an argument list, asserted without running anything."""

    def test_it_emits_the_four_fields_and_no_prompt(self):
        command = screen_mode_command(
            r"C:\tools\SetResolution.exe", 1920, 1200, 165, 32
        )

        assert command == [
            r"C:\tools\SetResolution.exe",
            "SET",
            "-w", "1920",
            "-h", "1200",
            "-f", "165",
            "-b", "32",
            "-noprompt",
        ]

    def test_it_never_carries_an_orientation_flag(self):
        command = screen_mode_command(r"C:\tools\SetResolution.exe", 1920, 1200, 165, 32)

        assert not [arg for arg in command if arg.lower().startswith("-o")]

    def test_without_a_rate_and_depth_the_call_stays_size_only(self):
        # Today's fix knows only the size; the flags appear once a mode is
        # chosen from the list.
        command = screen_mode_command(r"C:\tools\SetResolution.exe", 1920, 1080)

        assert command == [
            r"C:\tools\SetResolution.exe",
            "SET",
            "-w", "1920",
            "-h", "1080",
            "-noprompt",
        ]


# ---------------------------------------------------------------------------
# 5. The real tool call: capture and return, never enforce
# ---------------------------------------------------------------------------


class TestRealSizeToolCall:
    """The real call reads the tool's words and code; a bad code never raises."""

    @patch("main.subprocess")
    def test_the_captured_text_and_exit_code_come_back(self, mock_sub):
        mock_sub.run.return_value.stdout = "Switched Display Mode\n"
        mock_sub.run.return_value.returncode = 1

        text, code = set_screen_size(1920, 1200, 165, 32)

        assert text == "Switched Display Mode\n"
        assert code == 1
        mock_sub.run.assert_called_once()
        command = mock_sub.run.call_args[0][0]
        assert command[1:] == [
            "SET",
            "-w", "1920",
            "-h", "1200",
            "-f", "165",
            "-b", "32",
            "-noprompt",
        ]
        assert command[0].endswith("SetResolution.exe")
        assert "powershell" not in command
        assert mock_sub.run.call_args[1]["capture_output"] is True
        assert mock_sub.run.call_args[1]["text"] is True
        assert mock_sub.run.call_args[1].get("check", False) is False
