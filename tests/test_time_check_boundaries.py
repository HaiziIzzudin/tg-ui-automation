"""Time-check rule tests for ticket 03.

These tests drive the public source-timing builder and the finished-day check
with independent synthetic facts.  They pin exact source presentation intervals,
the separate classifications after the last picture, and both sides of the
day-accounting allowance across several approved pieces.
"""
import sys
from fractions import Fraction
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import cleanup_checks
from core import cleanup_engine
from core.cleanup_checks import DayMeasurement, PieceVerdict


DAY_NAME = "Alif_20260105_230000.mp4"


def _decimal(value):
    """Return an exact finite-decimal spelling of a Fraction."""
    value = Fraction(value)
    sign = "-" if value < 0 else ""
    value = abs(value)
    denominator = value.denominator
    twos = fives = 0
    while denominator % 2 == 0:
        denominator //= 2
        twos += 1
    while denominator % 5 == 0:
        denominator //= 5
        fives += 1
    assert denominator == 1, "test fact must be a finite decimal"
    places = max(twos, fives)
    scaled = value.numerator * (10 ** places) // value.denominator
    digits = str(scaled).rjust(places + 1, "0")
    if places:
        digits = digits[:-places] + "." + digits[-places:]
    return sign + digits


def _ticks(seconds, time_base):
    ticks = Fraction(seconds) / Fraction(time_base)
    assert ticks.denominator == 1
    return int(ticks)


def _header(
    *,
    start=0,
    duration=10,
    time_base=Fraction(1, 1000),
    audio=None,
    video_start=None,
    video_duration=None,
):
    """Build a synthetic ffprobe header report on one exact source clock.

    ``audio`` is ``(start_seconds, duration_seconds)`` or ``None`` for a
    soundless Clip.  Sound facts use a microsecond clock.
    """
    start = Fraction(start)
    duration = Fraction(duration)
    time_base = Fraction(time_base)
    video_start = start if video_start is None else Fraction(video_start)
    video_duration = duration if video_duration is None else Fraction(video_duration)
    lines = [
        "stream|index=0|codec_type=video|time_base=%d/%d|start_pts=%d|"
        "duration_ts=%d"
        % (
            time_base.numerator,
            time_base.denominator,
            _ticks(video_start, time_base),
            _ticks(video_duration, time_base),
        )
    ]
    if audio is not None:
        audio_start, audio_duration = (Fraction(item) for item in audio)
        audio_base = Fraction(1, 1_000_000)
        lines.append(
            "stream|index=1|codec_type=audio|time_base=1/1000000|start_pts=%d|"
            "duration_ts=%d"
            % (
                _ticks(audio_start, audio_base),
                _ticks(audio_duration, audio_base),
            )
        )
    lines.append(
        "format|start_time=%s|duration=%s"
        % (_decimal(start), _decimal(duration))
    )
    return cleanup_engine.parse_source_header("\n".join(lines))


def _packets(interval_ticks, *, time_base):
    """Build synthetic picture packet facts from (start_tick, duration_tick)."""
    lines = [
        "packet|pts=%d|duration=%d" % (int(start), int(duration))
        for start, duration in interval_ticks
    ]
    return cleanup_engine.parse_source_packets("\n".join(lines))


def _audio_for(header):
    """Build matching first-sound-stream packet facts from a header's sound span."""
    if not header.audio_seen:
        return None
    base = header.audio_time_base
    start_ticks = _ticks(header.audio_start, base)
    duration_ticks = _ticks(header.audio_duration, base)
    return cleanup_engine.parse_source_packets(
        "packet|pts=%d|duration=%d" % (start_ticks, duration_ticks)
    )


def _build_timing(header, packets):
    return cleanup_checks.build_source_timing(header, packets, _audio_for(header))


def _day(
    *,
    pieces=(300,),
    recorded=10.0,
    kept=10.0,
    missing=0.0,
    dead_tail=0.0,
    sound_only=0.0,
    source_time_problem="",
    rounding_slack=Fraction(0),
):
    total_pictures = sum(pieces)
    picture_seconds = float(Fraction(total_pictures, 30))
    return DayMeasurement(
        pictures=total_pictures,
        file_seconds=picture_seconds,
        picture_end_seconds=picture_seconds,
        pieces=tuple(PieceVerdict(pictures=count) for count in pieces),
        groups_joined=1,
        recorded_seconds=recorded,
        kept_seconds=kept,
        missing_seconds=missing,
        dead_tail_seconds=dead_tail,
        sound_only_seconds=sound_only,
        source_time_problem=source_time_problem,
        rounding_slack_seconds=rounding_slack,
        read_name=DAY_NAME,
        final_name=DAY_NAME,
    )


# ---------------------------------------------------------------------------
# Source presentation facts on one exact clock
# ---------------------------------------------------------------------------

class TestSourcePresentationIntervals:
    """Exact picture intervals across rates, origins and contradictions."""

    @pytest.mark.parametrize(
        "time_base,interval_ticks,declared,expected_span,expected_count",
        [
            (
                Fraction(1, 12800),
                [(0, 512), (512, 512), (1024, 512), (1536, 512), (2048, 512)],
                Fraction(1, 5),
                Fraction(1, 5),
                5,
            ),
            (
                Fraction(1, 90000),
                [
                    (0, 1500), (1500, 1500), (3000, 1500),
                    (4500, 1500), (6000, 1500), (7500, 1500),
                ],
                Fraction(1, 10),
                Fraction(1, 10),
                6,
            ),
            (
                Fraction(1, 30000),
                [(0, 1001), (1001, 1001), (2002, 1001)],
                Fraction(1001, 10000),
                Fraction(1001, 10000),
                3,
            ),
            (
                Fraction(1, 30000),
                [(0, 1500), (1500, 600), (2100, 1200)],
                Fraction(11, 100),
                Fraction(11, 100),
                3,
            ),
        ],
        ids=["25fps", "60fps", "29.97fps", "varying-durations"],
    )
    def test_varying_picture_rates_and_time_bases_keep_exact_span(
        self, time_base, interval_ticks, declared, expected_span, expected_count
    ):
        timing = _build_timing(
            _header(
                start=0,
                duration=declared,
                time_base=time_base,
                audio=(0, declared),
            ),
            _packets(interval_ticks, time_base=time_base),
        )

        assert timing.usable
        assert timing.declared == declared
        assert timing.picture_span == expected_span
        assert timing.picture_count == expected_count
        assert timing.sound_only == 0
        assert timing.dead_tail == 0

    def test_held_last_picture_covers_its_full_display_interval(self):
        time_base = Fraction(1, 30000)
        nine_regular = [(index * 1000, 1000) for index in range(9)]
        timing = _build_timing(
            _header(
                start=0,
                duration=Fraction(4, 5),
                time_base=time_base,
                audio=(0, Fraction(4, 5)),
            ),
            _packets(nine_regular + [(9000, 15000)], time_base=time_base),
        )

        assert timing.usable
        assert timing.picture_count == 10
        # The last picture starts at 0.3 s and is displayed for 0.5 s.
        assert timing.picture_end == Fraction(4, 5)
        assert timing.picture_span == Fraction(4, 5)
        assert timing.sound_only == 0
        assert timing.dead_tail == 0

    @pytest.mark.parametrize(
        "origin",
        [Fraction(100), Fraction(401, 4), Fraction(-3)],
        ids=["positive-shift", "fractional-shift", "negative-origin"],
    )
    def test_shifted_and_negative_origins_align_picture_and_sound(self, origin):
        time_base = Fraction(1, 1000)
        picture_tick = _ticks(origin, time_base)
        timing = _build_timing(
            _header(
                start=origin,
                duration=10,
                time_base=time_base,
                audio=(origin, 8),
            ),
            _packets([(picture_tick, 6000)], time_base=time_base),
        )

        assert timing.usable
        assert timing.picture_start == origin
        assert timing.picture_end == origin + 6
        assert timing.picture_span == 6
        assert timing.sound_end == origin + 8
        assert timing.sound_only == 2
        assert timing.dead_tail == 2
        assert timing.picture_span + timing.sound_only + timing.dead_tail == 10

    def test_declaration_shorter_than_proved_coverage_fails_d7_without_a_tail(self):
        time_base = Fraction(1, 1000)
        timing = _build_timing(
            _header(start=0, duration=8, time_base=time_base, audio=(0, 10)),
            _packets([(0, 10000)], time_base=time_base),
        )

        assert timing.usable
        assert timing.declared == 8
        assert timing.picture_span == 10
        assert timing.sound_only == 0
        assert timing.dead_tail == 0

        result = cleanup_checks.check_day_file(
            _day(
                pieces=(300,),
                recorded=timing.declared,
                kept=timing.picture_span,
                missing=0,
                dead_tail=timing.dead_tail,
                sound_only=timing.sound_only,
            )
        )

        assert not result.passed
        assert result.failures == ("D7",)
        assert "against the day's 8.00" in result.reason

    @pytest.mark.parametrize(
        "interval_ticks,problem_word",
        [
            ([(0, 4000), (5000, 5000)], "gap"),
            ([(0, 6000), (4000, 6000)], "overlap"),
        ],
        ids=["internal-gap", "internal-overlap"],
    )
    def test_internal_gap_or_overlap_is_rejected_without_invented_time(
        self, interval_ticks, problem_word
    ):
        time_base = Fraction(1, 1000)
        timing = _build_timing(
            _header(start=0, duration=10, time_base=time_base, audio=(0, 10)),
            _packets(interval_ticks, time_base=time_base),
        )

        assert not timing.usable
        assert problem_word in timing.problem
        assert timing.sound_only == 0
        assert timing.dead_tail == 0

    def test_picture_timing_outside_the_declared_container_is_unusable(self):
        time_base = Fraction(1, 1000)
        timing = _build_timing(
            _header(start=0, duration=10, time_base=time_base, audio=(0, 10)),
            _packets([(12000, 5000)], time_base=time_base),
        )

        assert not timing.usable
        assert "does not line up" in timing.problem
        assert timing.sound_only == 0
        assert timing.dead_tail == 0

    def test_late_start_is_a_shortfall_not_an_invented_tail(self):
        time_base = Fraction(1, 1000)
        timing = _build_timing(
            _header(start=0, duration=10, time_base=time_base, audio=(2, 8)),
            _packets([(2000, 8000)], time_base=time_base),
        )

        assert timing.usable
        assert timing.picture_span == 8
        assert timing.sound_only == 0
        assert timing.dead_tail == 0

        result = cleanup_checks.check_day_file(
            _day(
                pieces=(240,),
                recorded=10,
                kept=8,
                missing=0,
                dead_tail=timing.dead_tail,
                sound_only=timing.sound_only,
            )
        )

        assert not result.passed
        assert result.failures == ("D7",)


# ---------------------------------------------------------------------------
# What lies after the last picture, kept separate
# ---------------------------------------------------------------------------

class TestTimeAfterTheLastPicture:
    """Soundless, early sound, sound-only extension and recorder stop."""

    @pytest.mark.parametrize(
        "case,audio,declared,expected_sound_only,expected_dead_tail",
        [
            ("soundless", None, Fraction(10), 0, 0),
            ("sound-ends-before-picture", (0, 6), Fraction(10), 0, 0),
            ("sound-only-extension", (0, 12), Fraction(12), 2, 0),
            ("sound-only-then-stop", (0, 12), Fraction(15), 2, 3),
            ("soundless-with-declared-remainder", None, Fraction(12), 0, 2),
        ],
        ids=[
            "soundless",
            "sound-ends-before-picture",
            "sound-only-extension",
            "sound-only-then-stop",
            "soundless-with-declared-remainder",
        ],
    )
    def test_classifications_do_not_overlap_and_add_up_to_the_declaration(
        self, case, audio, declared, expected_sound_only, expected_dead_tail
    ):
        time_base = Fraction(1, 1000)
        timing = _build_timing(
            _header(
                start=0,
                duration=declared,
                time_base=time_base,
                audio=audio,
            ),
            _packets([(0, 10000)], time_base=time_base),
        )

        assert timing.usable
        assert timing.picture_span == 10
        assert timing.sound_only == expected_sound_only
        assert timing.dead_tail == expected_dead_tail
        assert (
            timing.picture_span + timing.sound_only + timing.dead_tail
            == timing.declared
        )

    def test_day_check_accepts_separately_proved_sound_only_and_stop_terms(self):
        result = cleanup_checks.check_day_file(
            _day(
                pieces=(300,),
                recorded=15,
                kept=10,
                missing=0,
                dead_tail=3,
                sound_only=2,
            )
        )

        assert result.passed
        assert result.failures == ()

    def test_day_check_reports_sound_only_and_stop_amounts_with_their_labels(self):
        result = cleanup_checks.check_day_file(
            _day(
                pieces=(300,),
                recorded=20,
                kept=10,
                missing=1,
                dead_tail=3,
                sound_only=2,
            )
        )

        assert not result.passed
        assert result.failures == ("D7",)
        assert "keeps 10.00 seconds" in result.reason
        assert "1.00 are missing" in result.reason
        assert "3.00 are where the recorder stopped" in result.reason
        assert "2.00 are sound-only and left out of the day file" in result.reason
        assert "16.00 seconds against the day's 20.00" in result.reason


# ---------------------------------------------------------------------------
# Both sides of the existing day-accounting allowance
# ---------------------------------------------------------------------------

class TestDayAccountingBoundaries:
    """One picture frame per approved piece, at and just around the edge."""

    FOUR_PIECES = (300, 300, 300, 300)
    FOUR_PIECE_ALLOWANCE = Fraction(4, 30)
    MICROSECOND = Fraction(1, 1_000_000)

    @pytest.mark.parametrize(
        "sign",
        [1, -1],
        ids=["overage", "shortage"],
    )
    @pytest.mark.parametrize(
        "position,delta",
        [
            ("at", FOUR_PIECE_ALLOWANCE),
            ("just-inside", FOUR_PIECE_ALLOWANCE - MICROSECOND),
            ("just-outside", FOUR_PIECE_ALLOWANCE + MICROSECOND),
        ],
        ids=["at", "just-inside", "just-outside"],
    )
    def test_allowance_both_signs_accumulates_across_four_pieces(
        self, sign, position, delta
    ):
        recorded = Fraction(40) - sign * delta
        result = cleanup_checks.check_day_file(
            _day(
                pieces=self.FOUR_PIECES,
                recorded=recorded,
                kept=Fraction(40),
            )
        )

        if position == "just-outside":
            assert not result.passed
            assert result.failures == ("D7",)
        else:
            assert result.passed
            assert result.failures == ()

    def test_accumulated_sound_only_and_stop_terms_meet_the_four_piece_allowance(self):
        within = cleanup_checks.check_day_file(
            _day(
                pieces=self.FOUR_PIECES,
                recorded=Fraction(40),
                kept=Fraction(40),
                sound_only=Fraction(2, 30),
                dead_tail=Fraction(2, 30),
            )
        )
        beyond = cleanup_checks.check_day_file(
            _day(
                pieces=self.FOUR_PIECES,
                recorded=Fraction(40),
                kept=Fraction(40),
                sound_only=Fraction(2, 30) + self.MICROSECOND,
                dead_tail=Fraction(2, 30),
            )
        )

        assert within.passed
        assert not beyond.passed
        assert beyond.failures == ("D7",)

    def test_proved_conversion_rounding_slack_covers_the_extra_gap(self):
        without_slack = cleanup_checks.check_day_file(
            _day(recorded=10.1, kept=10.0)
        )
        with_slack = cleanup_checks.check_day_file(
            _day(
                recorded=10.1,
                kept=10.0,
                rounding_slack=Fraction(1, 10),
            )
        )

        assert not without_slack.passed
        assert without_slack.failed == "D7"
        assert with_slack.passed, with_slack.reason

    @pytest.mark.parametrize(
        "case,recorded,expected_label",
        [
            ("shortage", Fraction(41), "41.00"),
            ("overage", Fraction(39), "39.00"),
        ],
    )
    def test_real_time_disagreement_fails_only_d7_with_exact_counts(
        self, case, recorded, expected_label
    ):
        result = cleanup_checks.check_day_file(
            _day(
                pieces=self.FOUR_PIECES,
                recorded=recorded,
                kept=Fraction(40),
            )
        )

        assert not result.passed
        assert result.failures == ("D7",)
        assert result.failed == "D7"
        assert f"against the day's {expected_label}" in result.reason
