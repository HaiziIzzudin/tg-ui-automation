"""Tests for the Screen Fix recipe and its shared size move.

``ensure_correct_screen`` owns the whole Screen Fix. It reads the primary
screen's current Rotation and size; when both already match the configuration
it returns at once without touching the screen. When either is off it warns
and runs three moves in a fixed order:

    1. turn the screen to Rotation 0 (always issued, even as a no-op),
    2. set the configured size through the size tool — but only when the size
       read at Rotation 0 is not already right, and only to a mode the tool's
       own list offers — never an orientation flag,
    3. turn the screen to the configured Rotation.

The size move is shared with the restore on the way out, and both are driven
here through four stand-ins: the rotation display, the size tool, the Windows
size reading and the mode-list reader. No test touches a real screen; every
wait is patched out.

The mode-list text below is the format the tool really prints, from the live
probe in the wayfinder evidence (``04-reliability/evidence/03-screen-fix-probe``).
"""
import logging
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import main
from main import ensure_correct_screen, read_screen_mode_list


CONFIGURED = (1920, 1200)


# ---------------------------------------------------------------------------
# The tool's printed list, as text
# ---------------------------------------------------------------------------

def list_text(rows, monitors=("1 Generic PnP Monitor * (Main)",)):
    """One run of the tool's full list, in the shape it really prints."""
    text = "Available Monitors\n------------------\n"
    text += "".join(f"{monitor}\n" for monitor in monitors)
    text += f"\nAvailable Display Modes ({len(rows)})\n"
    text += "-" * 30 + "\n"
    text += "".join(f"{row}\n" for row in rows)
    return text


FULL_LIST = list_text([
    "1920 x 1200, 60hz, 32bit",
    "1920 x 1200, 165hz, 32bit *",
    "1920 x 1080, 60hz, 32bit",
    "1280 x 720, 60hz, 16bit",
])

# Only one other size is offered: nothing the configured size can use.
OTHER_SIZE_LIST = list_text([
    "1920 x 1080, 60hz, 32bit",
    "1280 x 720, 60hz, 16bit",
])

# The same list read while the screen is sideways: every row carries the
# rotation marker, so a sideways list supplies nothing.
ROTATED_ONLY_LIST = list_text([
    "1920 x 1200, 60hz, 32bit, Rotate90",
    "1920 x 1200, 165hz, 32bit, Rotate90 *",
])


def success_answer(width, height, rate, depth=32):
    """The tool's own success sentence, printed the way the tool prints it."""
    return (
        "Switched Display Mode on Monitor Generic PnP Monitor to:\n"
        f"{width} x {height}, {rate}hz, {depth}bit\n"
    )


REFUSED_ANSWER = (
    "Couldn't find a matching Display Mode.\n"
    "\n"
    "Available Monitors\n"
    "------------------\n"
    "1 Generic PnP Monitor * (Main)\n"
    " 1200 x 1920 *\n"
)


# ---------------------------------------------------------------------------
# Fakes: the four stand-ins the procedure is given
# ---------------------------------------------------------------------------

class FakeDisplay:
    """Stand-in for the rotation library's primary display.

    ``turns`` records every requested turn. ``refuse`` holds the target
    degrees the screen refuses to turn to: it then stays where it is (a failed
    turn, not an exception). ``read_fails`` makes reading the Rotation raise.
    ``events``, when given, records turns interleaved with size calls.
    """

    def __init__(self, orientation=0, refuse=(), read_fails=False, events=None):
        self._orientation = orientation
        self.refuse = set(refuse)
        self.read_fails = read_fails
        self.turns = []
        self.orientation_reads = 0
        self.events = events

    @property
    def current_orientation(self):
        self.orientation_reads += 1
        if self.read_fails:
            raise RuntimeError("display read failed")
        return self._orientation

    def rotate_to(self, degrees):
        self.turns.append(degrees)
        if self.events is not None:
            self.events.append(("turn", degrees))
        if degrees in self.refuse:
            return  # the screen stays where it is
        self._orientation = degrees


class FakeScreenMetrics:
    """Stand-in for the Windows size reading.

    Holds the live landscape pair and answers it the way Windows does: width
    and height swapped while the screen sits at Rotation 90 or 270. Callable;
    counts every read in ``reads``. ``read_fails`` makes every call raise.
    """

    def __init__(self, width, height, display=None, read_fails=False):
        self.size = (width, height)
        self.display = display
        self.read_fails = read_fails
        self.reads = 0

    def __call__(self):
        self.reads += 1
        if self.read_fails:
            raise RuntimeError("screen size read failed")
        if self.display is not None and self.display.current_orientation in (90, 270):
            return (self.size[1], self.size[0])
        return self.size


class FakeSizeTool:
    """Stand-in for the real size tool.

    Callable; records every request as its four fields — width, height,
    refresh rate, bit depth — in ``requests``. ``answers`` scripts the tool's
    own words and exit code, one ``(text, code)`` pair per call, the last pair
    repeating. Without a script it answers with its own success sentence at
    the mode asked for. ``apply=False`` models a tool that says it switched
    while the panel did not change; ``fail=True`` makes every call raise.
    """

    def __init__(self, metrics, answers=None, apply=True, fail=False, events=None):
        self.metrics = metrics
        self.answers = list(answers) if answers is not None else None
        self.apply = apply
        self.fail = fail
        self.requests = []
        self.events = events

    def __call__(self, width, height, refresh_rate=None, bit_depth=None):
        self.requests.append((width, height, refresh_rate, bit_depth))
        if self.events is not None:
            self.events.append(("size", width, height, refresh_rate, bit_depth))
        if self.fail:
            raise RuntimeError("size tool failed")

        if self.answers:
            text, code = self.answers[min(len(self.requests) - 1, len(self.answers) - 1)]
        else:
            text = success_answer(width, height, refresh_rate or 60, bit_depth or 32)
            code = 0

        if self.apply and "Switched Display Mode" in text:
            self.metrics.size = (width, height)
        return text, code


class FakeModeList:
    """Stand-in for the size tool's mode-list reader.

    Callable; answers with one run of the tool's full printed list as text,
    one entry of ``text`` per read (the last entry repeating), and counts
    every read in ``reads``. ``fail=True`` makes every read raise.
    """

    def __init__(self, text=FULL_LIST, fail=False):
        self.texts = [text] if isinstance(text, str) else list(text)
        self.fail = fail
        self.reads = 0

    def __call__(self):
        self.reads += 1
        if self.fail:
            raise RuntimeError("mode list read failed")
        return self.texts[min(self.reads - 1, len(self.texts) - 1)]


# ---------------------------------------------------------------------------
# Running the procedure
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def fresh_run_state():
    """Every test starts as a fresh run: the once-per-run lines reset."""
    with patch.object(main, "_screen_mode_missing_reported", False):
        yield


def screen(orientation=0, width=1920, height=1200):
    """The rotation display and the Windows size reading, tied together."""
    display = FakeDisplay(orientation=orientation)
    return display, FakeScreenMetrics(width, height, display=display)


def run_fix(config, rotation, display, tool, metrics, modes):
    """Run the procedure once with the clock patched so waits are instant."""
    with patch("main.time"):
        return ensure_correct_screen(
            config, rotation, display, tool, metrics, modes
        )


def records(caplog):
    """The records this module's logger produced."""
    return [r for r in caplog.records if r.name == "main"]


def messages(caplog, level=None):
    """The messages this module logged, at ``level`` or at any level."""
    return [
        r.getMessage() for r in records(caplog)
        if level is None or r.levelno == level
    ]


def warnings(caplog):
    """The WARNING-or-worse records the procedure produced."""
    return [r for r in records(caplog) if r.levelno >= logging.WARNING]


# ---------------------------------------------------------------------------
# A screen that already matches
# ---------------------------------------------------------------------------

class TestScreenAlreadyCorrect:
    """When Rotation and size are both right the screen is never touched."""

    def test_a_matching_screen_is_not_touched_at_all(self, caplog):
        display, metrics = screen(orientation=0)
        tool = FakeSizeTool(metrics)
        modes = FakeModeList()

        with caplog.at_level(logging.DEBUG, logger="main"):
            run_fix(CONFIGURED, 0, display, tool, metrics, modes)

        assert display.turns == []
        assert tool.requests == []
        assert modes.reads == 0
        assert all(r.levelno == logging.DEBUG for r in records(caplog))

    def test_a_matching_portrait_screen_is_not_touched_at_all(self):
        # At 90 the OS reports the pair swapped; that is the configured size.
        display, metrics = screen(orientation=90, width=1920, height=1200)
        tool = FakeSizeTool(metrics)
        modes = FakeModeList()

        run_fix(CONFIGURED, 90, display, tool, metrics, modes)

        assert display.turns == []
        assert tool.requests == []
        assert modes.reads == 0


# ---------------------------------------------------------------------------
# Promise 1: already right at Rotation 0 — the tool is not run
# ---------------------------------------------------------------------------

class TestAlreadyRightAtRotationZero:
    """A rotation-only correction must not touch the refresh rate."""

    def test_a_rotation_only_fix_runs_no_tool(self):
        # The panel is already 1920x1200; only the Rotation is off. After the
        # turn to 0 the size reads right, so the tool never runs.
        display, metrics = screen(orientation=90)
        tool = FakeSizeTool(metrics)
        modes = FakeModeList()

        run_fix(CONFIGURED, 0, display, tool, metrics, modes)

        assert tool.requests == []
        assert modes.reads == 0
        assert display.turns == [0, 0]      # move 1, and the always-issued move 3
        assert display.current_orientation == 0

    def test_the_skip_line_is_debug_and_names_the_size_rotation_and_refresh(
        self, caplog
    ):
        display, metrics = screen(orientation=90)
        tool = FakeSizeTool(metrics)

        with caplog.at_level(logging.DEBUG, logger="main"):
            run_fix(CONFIGURED, 0, display, tool, metrics, FakeModeList())

        skipped = [
            r for r in records(caplog) if "Size tool not run" in r.getMessage()
        ]
        assert len(skipped) == 1
        assert skipped[0].levelno == logging.DEBUG
        message = skipped[0].getMessage()
        assert "1920x1200" in message
        assert "Rotation 0 deg" in message
        assert "refresh rate is left as it is" in message

    def test_a_rotation_only_cycle_warns_once_about_the_rotation(self, caplog):
        # Live check step 3. The screen was turned by hand, so Windows reports the
        # turned pair; that pair says nothing about the size once the screen is
        # back at Rotation 0, and the size move reads it again there. So the log
        # carries exactly one warning, and it is the Rotation's.
        display, metrics = screen(orientation=90)
        tool = FakeSizeTool(metrics)

        with caplog.at_level(logging.INFO, logger="main"):
            run_fix(CONFIGURED, 0, display, tool, metrics, FakeModeList())

        said = warnings(caplog)
        assert len(said) == 1
        assert said[0].getMessage().startswith("Rotation mismatch")

    def test_a_genuine_size_mismatch_still_warns_about_the_resolution(
        self, caplog
    ):
        # The size warning is the one that must survive: at the right Rotation the
        # reported pair is the size the screen really holds, and it is wrong.
        display, metrics = screen(orientation=0, width=1600, height=1200)
        tool = FakeSizeTool(metrics)

        with caplog.at_level(logging.INFO, logger="main"):
            run_fix(CONFIGURED, 0, display, tool, metrics, FakeModeList())

        said = warnings(caplog)
        assert len(said) == 1
        assert said[0].getMessage().startswith(
            "Resolution mismatch: current 1600x1200, expected 1920x1200"
        )


# ---------------------------------------------------------------------------
# A genuine size change
# ---------------------------------------------------------------------------

class TestSizeChange:
    """The size changes only to a mode the tool's own list offers."""

    def test_the_best_32_bit_mode_is_asked_for(self):
        # The panel is 1600x1200 and the configured size is 1920x1200; the
        # list offers 60 and 165, so 165 is asked for.
        display, metrics = screen(orientation=0, width=1600, height=1200)
        tool = FakeSizeTool(metrics)
        modes = FakeModeList()

        run_fix(CONFIGURED, 0, display, tool, metrics, modes)

        assert tool.requests == [(1920, 1200, 165, 32)]
        assert modes.reads == 1
        assert display.turns == [0, 0]
        assert display.current_orientation == 0

    def test_a_genuine_size_change_sets_the_size_as_written_never_swapped(self):
        # The configured Rotation is 90, so the OS reports the pair swapped at
        # the end; the size is still set from the configured pair as written,
        # while the screen is at Rotation 0.
        display, metrics = screen(orientation=90, width=1600, height=1200)
        tool = FakeSizeTool(metrics)
        modes = FakeModeList()

        run_fix(CONFIGURED, 90, display, tool, metrics, modes)

        assert tool.requests[0][:2] == (1920, 1200)
        assert display.turns == [0, 90]
        assert display.current_orientation == 90

    def test_only_the_size_is_wrong_after_the_turn_to_rotation_0(self):
        # At 90 the panel is 1600x1200, so it reports (1200,1600): the Rotation
        # is right and the size is not, and after the turn to 0 the size is
        # still 1600x1200 — a genuine size change, not a Rotation-only fix.
        display, metrics = screen(orientation=90, width=1600, height=1200)
        tool = FakeSizeTool(metrics)

        run_fix((1920, 1200), 90, display, tool, metrics, FakeModeList())

        assert tool.requests == [(1920, 1200, 165, 32)]
        assert display.turns == [0, 90]


# ---------------------------------------------------------------------------
# Promises 3 and 4: no mode at the configured size
# ---------------------------------------------------------------------------

class TestNoModeAtTheSize:
    """Nothing is set, one warning names the display, the final turn runs."""

    def test_no_row_at_the_size_means_nothing_is_set(self, caplog):
        display, metrics = screen(orientation=0, width=1600, height=900)
        tool = FakeSizeTool(metrics)

        with caplog.at_level(logging.DEBUG, logger="main"):
            run_fix(CONFIGURED, 90, display, tool, metrics, FakeModeList(OTHER_SIZE_LIST))

        assert tool.requests == []
        assert display.turns == [0, 90]     # the final turn still runs
        assert display.current_orientation == 90
        line = main.screen_no_mode_line(1920, 1200, "Generic PnP Monitor", 1)
        assert line in messages(caplog, logging.WARNING)

    def test_only_rotated_rows_supply_nothing(self, caplog):
        display, metrics = screen(orientation=0, width=1600, height=900)
        tool = FakeSizeTool(metrics)

        with caplog.at_level(logging.WARNING, logger="main"):
            run_fix(CONFIGURED, 90, display, tool, metrics, FakeModeList(ROTATED_ONLY_LIST))

        assert tool.requests == []
        assert display.turns == [0, 90]
        assert warnings(caplog)


# ---------------------------------------------------------------------------
# Promise 5: an unusable list
# ---------------------------------------------------------------------------

class TestAnUnusableList:
    """Nothing is set, one warning per occurrence, nothing raises."""

    UNUSABLE = (
        "Size tool returned no usable mode list; the size is left as it is "
        "and the check repeats next cycle."
    )

    def test_an_unparseable_list_warns_once_and_sets_nothing(self, caplog):
        display, metrics = screen(orientation=0, width=1600, height=900)
        tool = FakeSizeTool(metrics)
        modes = FakeModeList("no mode rows here at all\n")

        with caplog.at_level(logging.WARNING, logger="main"):
            run_fix(CONFIGURED, 90, display, tool, metrics, modes)

        assert tool.requests == []
        assert display.turns == [0, 90]
        assert messages(caplog, logging.WARNING).count(self.UNUSABLE) == 1

    def test_a_list_that_cannot_be_read_warns_once_and_sets_nothing(self, caplog):
        display, metrics = screen(orientation=0, width=1600, height=900)
        tool = FakeSizeTool(metrics)
        modes = FakeModeList(fail=True)

        with caplog.at_level(logging.WARNING, logger="main"):
            run_fix(CONFIGURED, 90, display, tool, metrics, modes)

        assert tool.requests == []
        assert display.turns == [0, 90]
        assert messages(caplog, logging.WARNING).count(self.UNUSABLE) == 1

    def test_the_warning_comes_on_every_cycle(self, caplog):
        display, metrics = screen(orientation=0, width=1600, height=900)
        tool = FakeSizeTool(metrics)
        modes = FakeModeList(fail=True)

        with caplog.at_level(logging.WARNING, logger="main"):
            run_fix(CONFIGURED, 90, display, tool, metrics, modes)
            run_fix(CONFIGURED, 90, display, tool, metrics, modes)

        assert messages(caplog, logging.WARNING).count(self.UNUSABLE) == 2


# ---------------------------------------------------------------------------
# Promise 6 and 7: one retry, and its list read is used
# ---------------------------------------------------------------------------

class TestTheRetry:
    """A failure gets exactly one more attempt, through the same step."""

    FIRST_LIST = list_text(["1920 x 1200, 165hz, 32bit *"])
    SECOND_LIST = list_text(["1920 x 1200, 120hz, 32bit *"])

    def test_a_refusal_gets_one_more_attempt_with_a_fresh_list_read(self):
        display, metrics = screen(orientation=0, width=1600, height=900)
        tool = FakeSizeTool(
            metrics, answers=[(REFUSED_ANSWER, 0), (success_answer(1920, 1200, 120), 0)]
        )
        modes = FakeModeList([self.FIRST_LIST, self.SECOND_LIST])

        run_fix(CONFIGURED, 0, display, tool, metrics, modes)

        assert modes.reads == 2
        assert tool.requests == [
            (1920, 1200, 165, 32),
            (1920, 1200, 120, 32),   # the second list's rate, not the first
        ]
        assert display.turns == [0, 0]
        assert display.current_orientation == 0

    def test_two_refusals_end_the_cycle_with_one_warning_and_ask_twice(
        self, caplog
    ):
        display, metrics = screen(orientation=0, width=1600, height=900)
        tool = FakeSizeTool(metrics, answers=[(REFUSED_ANSWER, 0)])
        modes = FakeModeList(FULL_LIST)

        with caplog.at_level(logging.WARNING, logger="main"):
            run_fix(CONFIGURED, 90, display, tool, metrics, modes)

        assert len(tool.requests) == 2
        assert modes.reads == 2
        assert display.turns == [0, 90]     # the final turn still runs
        closing = [
            m for m in messages(caplog, logging.WARNING)
            if "will retry next cycle" in m
        ]
        assert len(closing) == 1

    def test_the_next_cycle_is_free_to_try_again(self):
        display, metrics = screen(orientation=0, width=1600, height=900)
        tool = FakeSizeTool(metrics, answers=[(REFUSED_ANSWER, 0)])
        modes = FakeModeList(FULL_LIST)

        run_fix(CONFIGURED, 0, display, tool, metrics, modes)
        run_fix(CONFIGURED, 0, display, tool, metrics, modes)

        assert len(tool.requests) == 4

    def test_the_refusal_warning_names_sentence_ask_display_and_rotation(
        self, caplog
    ):
        display, metrics = screen(orientation=0, width=1600, height=900)
        tool = FakeSizeTool(metrics, answers=[(REFUSED_ANSWER, 0)])

        with caplog.at_level(logging.WARNING, logger="main"):
            run_fix(CONFIGURED, 0, display, tool, metrics, FakeModeList(FULL_LIST))

        refusal = [
            r for r in warnings(caplog) if "Size tool refused" in r.getMessage()
        ]
        assert len(refusal) == 2
        message = refusal[0].getMessage()
        assert "Couldn't find a matching Display Mode." in message
        assert "Asked for 1920x1200 at 165hz, 32bit" in message
        assert "Generic PnP Monitor" in message
        assert "Rotation 0 deg" in message


# ---------------------------------------------------------------------------
# Promise 9: never a size request on an unverified screen
# ---------------------------------------------------------------------------

class TestNeverSideways:
    """A screen that will not reach Rotation 0 gets no size call at all."""

    def test_no_size_is_asked_for_while_the_screen_is_not_at_rotation_0(
        self, caplog
    ):
        display, metrics = screen(
            orientation=90, width=1600, height=1200
        )
        display.refuse = {0}
        tool = FakeSizeTool(metrics)
        modes = FakeModeList()

        with caplog.at_level(logging.WARNING, logger="main"):
            run_fix(CONFIGURED, 90, display, tool, metrics, modes)

        assert display.turns == [0, 0]      # two attempts, then the fix stops
        assert tool.requests == []
        assert modes.reads == 0             # the list is not even read
        assert warnings(caplog)


# ---------------------------------------------------------------------------
# Promises 10, 11, 12: the answer is judged, the read-back decides
# ---------------------------------------------------------------------------

class TestTheAnswerAndTheReadBack:
    """Words say success; the exit code can veto it; the read-back decides."""

    def test_a_claimed_success_without_the_size_changing_is_a_failed_attempt(
        self, caplog
    ):
        display, metrics = screen(orientation=0, width=1600, height=900)
        tool = FakeSizeTool(metrics, apply=False)

        with caplog.at_level(logging.WARNING, logger="main"):
            run_fix(CONFIGURED, 0, display, tool, metrics, FakeModeList())

        assert len(tool.requests) == 2
        assert any("Windows reports" in r.getMessage() for r in warnings(caplog))
        assert display.turns == [0, 0]

    def test_a_claimed_success_with_the_size_applied_ends_on_the_first_attempt(
        self, caplog
    ):
        display, metrics = screen(orientation=0, width=1600, height=900)
        tool = FakeSizeTool(metrics)

        with caplog.at_level(logging.WARNING, logger="main"):
            run_fix(CONFIGURED, 0, display, tool, metrics, FakeModeList())

        assert len(tool.requests) == 1
        assert not [
            r for r in warnings(caplog) if "Size tool" in r.getMessage()
        ]

    def test_a_non_zero_exit_code_can_veto_a_success(self, caplog):
        display, metrics = screen(orientation=0, width=1600, height=900)
        tool = FakeSizeTool(
            metrics, answers=[(success_answer(1920, 1200, 165), 1)]
        )

        with caplog.at_level(logging.WARNING, logger="main"):
            run_fix(CONFIGURED, 0, display, tool, metrics, FakeModeList())

        assert len(tool.requests) == 2
        assert any("code 1" in r.getMessage() for r in warnings(caplog))
        assert not [
            r for r in records(caplog) if "Size tool said:" in r.getMessage()
        ]

    def test_an_unrecognised_answer_gets_the_one_retry(self, caplog):
        display, metrics = screen(orientation=0, width=1600, height=900)
        tool = FakeSizeTool(
            metrics,
            answers=[
                ("Done.\n", 0),
                (success_answer(1920, 1200, 165), 0),
            ],
        )

        with caplog.at_level(logging.DEBUG, logger="main"):
            run_fix(CONFIGURED, 0, display, tool, metrics, FakeModeList())

        assert len(tool.requests) == 2
        assert any("unrecognised" in r.getMessage() for r in warnings(caplog))
        assert any("Size tool said:" in m for m in messages(caplog))
        assert display.current_orientation == 0


# ---------------------------------------------------------------------------
# Promise 13: the refresh rate is reported, never corrected
# ---------------------------------------------------------------------------

class TestRefreshRate:
    """A rate other than the one asked for is one warning, not a retry."""

    def test_a_refresh_mismatch_is_reported_once_and_never_corrected(self, caplog):
        display, metrics = screen(orientation=0, width=1600, height=900)
        tool = FakeSizeTool(
            metrics,
            answers=[(success_answer(1920, 1200, 60), 0)],
        )

        with caplog.at_level(logging.WARNING, logger="main"):
            run_fix(CONFIGURED, 0, display, tool, metrics, FakeModeList())

        assert len(tool.requests) == 1      # the retry is not spent
        size_warnings = [
            m for m in messages(caplog, logging.WARNING)
            if m.startswith("Size tool")
        ]
        assert size_warnings == [
            "Size tool reported 60hz after being asked for 165hz."
        ]
        assert not [
            m for m in messages(caplog, logging.WARNING)
            if "will retry next cycle" in m
        ]
        assert display.current_orientation == 0


# ---------------------------------------------------------------------------
# The log table
# ---------------------------------------------------------------------------

class TestTheLogTable:
    """Every line of the table, at its stated level."""

    def test_the_mode_list_verdict_is_info(self, caplog):
        display, metrics = screen(orientation=0, width=1600, height=900)
        tool = FakeSizeTool(metrics)

        with caplog.at_level(logging.INFO, logger="main"):
            run_fix(CONFIGURED, 0, display, tool, metrics, FakeModeList())

        assert (
            "Size tool mode list: 4 modes on Generic PnP Monitor (Main)."
            in messages(caplog, logging.INFO)
        )

    def test_the_offered_and_asked_line_is_info(self, caplog):
        display, metrics = screen(orientation=0, width=1600, height=900)
        tool = FakeSizeTool(metrics)

        with caplog.at_level(logging.INFO, logger="main"):
            run_fix(CONFIGURED, 0, display, tool, metrics, FakeModeList())

        assert (
            "Size tool: 1920x1200 is offered at 60hz and 165hz; "
            "asking for 165hz, 32bit."
            in messages(caplog, logging.INFO)
        )

    def test_the_tools_own_sentence_is_quoted_verbatim_at_info(self, caplog):
        sentence = (
            "Switched Display Mode on Monitor 'Generic PnP Monitor' to: "
            "1920 x 1200, 165hz, 32bit."
        )
        display, metrics = screen(orientation=0, width=1600, height=900)
        tool = FakeSizeTool(metrics, answers=[(sentence + "\n", 0)])

        with caplog.at_level(logging.INFO, logger="main"):
            run_fix(CONFIGURED, 0, display, tool, metrics, FakeModeList())

        said = [r for r in records(caplog) if "Size tool said:" in r.getMessage()]
        assert len(said) == 1
        assert said[0].levelno == logging.INFO
        assert said[0].getMessage() == f"Size tool said: {sentence}"

    def test_the_raw_output_is_mirrored_one_debug_line_per_line(self, caplog):
        answer = success_answer(1920, 1200, 165)
        display, metrics = screen(orientation=0, width=1600, height=900)
        tool = FakeSizeTool(metrics, answers=[(answer, 0)])

        with caplog.at_level(logging.DEBUG, logger="main"):
            run_fix(CONFIGURED, 0, display, tool, metrics, FakeModeList())

        tool_lines = ("Size tool: Switched Display Mode on Monitor Generic PnP "
                      "Monitor to:", "Size tool: 1920 x 1200, 165hz, 32bit")
        mirrored = [
            r for r in records(caplog)
            if r.levelno == logging.DEBUG and r.getMessage() in tool_lines
        ]
        assert [r.getMessage() for r in mirrored] == [
            "Size tool: Switched Display Mode on Monitor Generic PnP Monitor to:",
            "Size tool: 1920 x 1200, 165hz, 32bit",
        ]

    def test_the_exit_code_and_command_are_debug(self, caplog):
        display, metrics = screen(orientation=0, width=1600, height=900)
        tool = FakeSizeTool(metrics)

        with caplog.at_level(logging.DEBUG, logger="main"):
            run_fix(CONFIGURED, 0, display, tool, metrics, FakeModeList())

        called = [
            r for r in records(caplog) if "exit code 0, called SET" in r.getMessage()
        ]
        assert len(called) == 1
        assert called[0].levelno == logging.DEBUG
        assert called[0].getMessage() == (
            "Size tool: exit code 0, called SET -w 1920 -h 1200 "
            "-f 165 -b 32 -noprompt."
        )

    def test_the_no_mode_line_warns_once_then_debugs(self, caplog):
        display, metrics = screen(orientation=0, width=1600, height=900)
        tool = FakeSizeTool(metrics)
        modes = FakeModeList(OTHER_SIZE_LIST)
        line = main.screen_no_mode_line(1920, 1200, "Generic PnP Monitor", 1)

        with caplog.at_level(logging.DEBUG, logger="main"):
            run_fix(CONFIGURED, 0, display, tool, metrics, modes)
            run_fix(CONFIGURED, 0, display, tool, metrics, modes)

        at_warning = [r for r in records(caplog) if r.getMessage() == line
                      and r.levelno == logging.WARNING]
        at_debug = [r for r in records(caplog) if r.getMessage() == line
                    and r.levelno == logging.DEBUG]
        assert len(at_warning) == 1
        assert len(at_debug) == 1

    def test_the_multi_display_sentence_is_added_once_per_run(self, caplog):
        rows = ["1920 x 1080, 60hz, 32bit"]
        two_displays = list_text(
            rows,
            monitors=(
                "1 Generic PnP Monitor * (Main)",
                "2 DELL U2412M",
            ),
        )
        display, metrics = screen(orientation=0, width=1600, height=900)
        tool = FakeSizeTool(metrics)

        with caplog.at_level(logging.WARNING, logger="main"):
            run_fix(CONFIGURED, 0, display, tool, metrics,
                    FakeModeList(two_displays))

        expected = (
            "No 1920x1200 mode on the Windows main display "
            "(Generic PnP Monitor; 2 displays attached). The Screen Fix only "
            "ever changes the main display. If the screen meant here is not "
            "the main display, make it the main display in Windows settings."
        )
        assert expected in messages(caplog, logging.WARNING)


# ---------------------------------------------------------------------------
# Promise 15: nothing ever raises
# ---------------------------------------------------------------------------

class TestNeverRaises:
    """Whatever the four stand-ins do, nothing escapes the procedure."""

    def test_a_rotation_read_failure_warns_and_touches_nothing(self, caplog):
        display = FakeDisplay(orientation=0, read_fails=True)
        metrics = FakeScreenMetrics(1920, 1200, display=display)
        tool = FakeSizeTool(metrics)

        with caplog.at_level(logging.WARNING, logger="main"):
            assert run_fix(
                CONFIGURED, 0, display, tool, metrics, FakeModeList()
            ) is None

        assert display.turns == []
        assert tool.requests == []
        assert warnings(caplog)

    def test_a_size_read_failure_warns_and_touches_nothing(self, caplog):
        display, _ = screen()
        metrics = FakeScreenMetrics(1920, 1200, display=display, read_fails=True)
        tool = FakeSizeTool(metrics)

        with caplog.at_level(logging.WARNING, logger="main"):
            run_fix(CONFIGURED, 0, display, tool, metrics, FakeModeList())

        assert display.turns == []
        assert tool.requests == []
        assert warnings(caplog)

    def test_the_size_tool_raising_never_raises(self, caplog):
        display, metrics = screen(orientation=0, width=1600, height=900)
        tool = FakeSizeTool(metrics, fail=True)

        with caplog.at_level(logging.WARNING, logger="main"):
            run_fix(CONFIGURED, 0, display, tool, metrics, FakeModeList())

        # Two attempts, each carrying the four fields of the chosen mode.
        assert tool.requests == [
            (1920, 1200, 165, 32),
            (1920, 1200, 165, 32),
        ]
        assert metrics.reads == 2     # the initial read and the size move's own
        assert display.turns == [0, 0]      # the final turn still runs
        assert warnings(caplog)

    def test_a_rotation_read_back_raising_never_raises(self):
        class FlakyDisplay:
            """First read works; every later read-back raises; turns raise."""

            def __init__(self):
                self.reads = 0
                self.turns = []

            @property
            def current_orientation(self):
                self.reads += 1
                if self.reads == 1:
                    return 90
                raise RuntimeError("read-back failed")

            def rotate_to(self, degrees):
                self.turns.append(degrees)
                raise RuntimeError("turn failed")

        display = FlakyDisplay()
        metrics = FakeScreenMetrics(1600, 1200)
        tool = FakeSizeTool(metrics)

        assert run_fix(CONFIGURED, 0, display, tool, metrics, FakeModeList()) is None

        assert display.turns == [0, 0]      # two attempts, then the fix stops
        assert tool.requests == []

    def test_every_stand_in_raising_at_once_never_raises(self):
        display = FakeDisplay(orientation=0, read_fails=True)
        metrics = FakeScreenMetrics(1920, 1200, display=display, read_fails=True)
        tool = FakeSizeTool(metrics, fail=True)
        modes = FakeModeList(fail=True)

        assert run_fix(CONFIGURED, 0, display, tool, metrics, modes) is None

    def test_a_size_read_back_raising_never_raises(self):
        class FlakyMetrics:
            """First read works, the rest raise."""

            def __init__(self):
                self.reads = 0

            def __call__(self):
                self.reads += 1
                if self.reads == 1:
                    return (1600, 900)
                raise RuntimeError("size read-back failed")

        display = FakeDisplay(orientation=0)
        metrics = FlakyMetrics()
        tool = FakeSizeTool(FakeScreenMetrics(1920, 1200))

        assert run_fix(CONFIGURED, 0, display, tool, metrics, FakeModeList()) is None

        assert display.turns == [0, 0]


# ---------------------------------------------------------------------------
# The rest of the recipe's shape
# ---------------------------------------------------------------------------

class TestTheThreeMoves:
    """All three moves run, in the fixed order, whatever else happens."""

    def test_both_wrong_in_fixed_order(self):
        events = []
        display = FakeDisplay(orientation=90, events=events)
        metrics = FakeScreenMetrics(1600, 1200, display=display)
        tool = FakeSizeTool(metrics, events=events)

        run_fix(CONFIGURED, 180, display, tool, metrics, FakeModeList())

        assert [event[0] for event in events] == ["turn", "size", "turn"]
        assert events[0] == ("turn", 0)
        assert events[2] == ("turn", 180)

    def test_a_target_rotation_of_0_issues_the_no_op_turns(self):
        display, metrics = screen(orientation=0, width=1600, height=900)
        tool = FakeSizeTool(metrics)

        run_fix(CONFIGURED, 0, display, tool, metrics, FakeModeList())

        assert display.turns == [0, 0]

    def test_a_target_rotation_of_180_routes_through_0(self):
        display = FakeDisplay(orientation=180)
        metrics = FakeScreenMetrics(1600, 1200, display=display)
        tool = FakeSizeTool(metrics)

        run_fix(CONFIGURED, 180, display, tool, metrics, FakeModeList())

        assert display.turns == [0, 180]

    def test_a_failed_final_turn_does_not_raise_and_is_retried_next_cycle(
        self, caplog
    ):
        display, metrics = screen(orientation=0, width=1600, height=900)
        display.refuse = {90}
        tool = FakeSizeTool(metrics)

        with caplog.at_level(logging.WARNING, logger="main"):
            run_fix(CONFIGURED, 90, display, tool, metrics, FakeModeList())

        assert display.turns == [0, 90, 90]
        assert display.current_orientation == 0
        assert warnings(caplog)


# ---------------------------------------------------------------------------
# The real readers: the bundled tool, without a shell
# ---------------------------------------------------------------------------

class TestRealModeListReader:
    """The real reader asks the bundled tool for its list, without a shell."""

    @patch("main.subprocess")
    def test_it_returns_the_text_the_tool_printed(self, mock_sub):
        mock_sub.run.return_value.stdout = " 1920x1200  165hz 32bit *\n"

        text = read_screen_mode_list()

        assert text == " 1920x1200  165hz 32bit *\n"
        mock_sub.run.assert_called_once()
        command = mock_sub.run.call_args[0][0]
        assert "powershell" not in command
        assert command[1:] == ["LIST", "-la"]
        assert command[0].endswith("SetResolution.exe")
        assert mock_sub.run.call_args[1]["capture_output"] is True
        assert mock_sub.run.call_args[1]["text"] is True


class TestTheDisplayDescription:
    """The display's name and count come from what the tool printed."""

    def test_the_name_comes_from_the_monitor_header(self):
        assert main.describe_screen_display(FULL_LIST) == (
            "Generic PnP Monitor", 1,
        )

    def test_the_selected_monitor_is_the_one_named(self):
        text = list_text(
            ["1920 x 1200, 60hz, 32bit"],
            monitors=("1 DELL U2412M", "2 Generic PnP Monitor * (Main)"),
        )

        assert main.describe_screen_display(text) == ("Generic PnP Monitor", 2)

    def test_a_bare_size_line_is_not_a_monitor(self):
        # The tool's own refusal output prints sizes without a refresh rate;
        # such a line is never a display name.
        text = FULL_LIST + " 1200 x 1920 *\n"

        assert main.describe_screen_display(text) == ("Generic PnP Monitor", 1)

    def test_a_list_with_no_header_never_raises(self):
        name, count = main.describe_screen_display("no header here\n")

        assert name
        assert count == 1

    def test_no_text_at_all_never_raises(self):
        assert main.describe_screen_display(None) == ("the Windows main display", 1)
