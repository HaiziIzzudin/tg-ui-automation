"""Tests for the checks the Daily Cleanup judges everything by.

Every check here is a plain function over decoded numbers: no test starts a
process and no test touches a real file. The numbers a test hands in are the ones
a decode produced in the measurements quoted in the spec's numbers table (U1-U6,
F1-F5, D1-D7), so a passing test says "this shape of a Clip is admitted" and a
failing one says "this shape is refused, for this stated reason".

The tolerances are asserted from both sides every time: the widest number that
passes, and the smallest number that fails. That is what keeps the bands from
silently widening.
"""
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import test_seam
from core import cleanup_checks
from core import clip_normalizer
from core.cleanup_checks import (
    SOUND_ABSENT,
    SOUND_BUILT,
    SOUND_KEPT,
    UnitMeasurement,
)


# One sound (AAC) frame at 48 kHz is 1024 samples, 21.333 ms. It is a physical
# bound, never an opinion.
SOUND_FRAME_SECONDS = 1024 / 48000


def unit(
    pictures=300,
    recording_seconds=10.0,
    own_pictures=None,
    sound=SOUND_KEPT,
    sound_seconds=None,
    silence_declared=False,
    decode_failures=0,
    retimed=False,
):
    """Return one Clip's decoded numbers, as its own decodes reported them.

    ``pictures`` is the count through the day's 30-a-second conversion, and
    ``recording_seconds`` is what the file's own picture decode says its picture
    timeline ends at. ``sound_seconds`` defaults to that same figure, which is
    what a healthy Clip's sound decode reports: the two streams end together.
    """
    return UnitMeasurement(
        pictures=pictures,
        recording_seconds=recording_seconds,
        own_pictures=pictures if own_pictures is None else own_pictures,
        sound=sound,
        sound_seconds=(
            recording_seconds if sound_seconds is None else sound_seconds
        ),
        silence_declared=silence_declared,
        decode_failures=decode_failures,
        retimed=retimed,
    )


# ---------------------------------------------------------------------------
# U1 / U5 - one clean decode, and at least one picture
# ---------------------------------------------------------------------------

class TestADecodeAndItsPictures:
    """U1: zero decode failures. U5: more than zero pictures."""

    def test_a_clip_that_decodes_cleanly_and_holds_pictures_passes(self):
        result = cleanup_checks.check_unit(unit(pictures=300, recording_seconds=10.0))

        assert result.passed
        assert result.failed == ""
        assert result.reason == ""
        assert result.note == ""

    def test_one_failed_picture_is_refused_naming_the_decode(self):
        result = cleanup_checks.check_unit(
            unit(pictures=300, recording_seconds=10.0, decode_failures=1)
        )

        assert not result.passed
        assert result.failed == "U1"
        assert "did not decode cleanly" in result.reason
        assert "1 picture" in result.reason

    def test_a_clip_that_holds_no_picture_is_refused(self):
        # A decode that produced nothing is not an empty success: there is
        # nothing to put in a day.
        result = cleanup_checks.check_unit(
            unit(pictures=0, recording_seconds=0.0, sound=SOUND_ABSENT)
        )

        assert not result.passed
        assert result.failed == "U5"
        assert "no pictures" in result.reason

    def test_the_decode_is_judged_before_the_pictures(self):
        # A file that produced nothing AND failed a decode says the decode
        # failed: the cause is never reported as an emptiness.
        result = cleanup_checks.check_unit(
            unit(
                pictures=0,
                recording_seconds=0.0,
                sound=SOUND_ABSENT,
                decode_failures=3,
            )
        )

        assert result.failed == "U1"

    def test_the_failures_are_reported_in_table_order(self):
        # A file wrong in every way reports the most fundamental rule first and
        # still names the rest, so a step can log all of them without re-judging.
        result = cleanup_checks.check_unit(
            unit(
                pictures=400,
                recording_seconds=10.0,
                sound_seconds=10.5,
                decode_failures=2,
            )
        )

        assert result.failures == ("U1", "U2", "U3", "U4")
        assert "did not decode cleanly" in result.reason


# ---------------------------------------------------------------------------
# U2 / U3 - the picture count, and the picture time, against its own recording
# ---------------------------------------------------------------------------

class TestThePictureAgainstItsRecordedTime:
    """U2: +-2 pictures (+-3 re-timed). U3: +-0.1 seconds."""

    def test_a_count_on_the_recording_time_passes(self):
        result = cleanup_checks.check_unit(unit(pictures=300, recording_seconds=10.0))

        assert result.passed

    def test_two_pictures_apart_still_passes(self):
        # Two pictures over ten seconds is 0.67 % of the Clip: the rounding a
        # variable-rate source makes when it is laid on the 30-a-second grid.
        result = cleanup_checks.check_unit(
            unit(pictures=302, recording_seconds=10.0)
        )

        assert result.passed

    def test_three_pictures_apart_fails_when_the_picture_was_not_re_timed(self):
        result = cleanup_checks.check_unit(
            unit(pictures=303, recording_seconds=10.0)
        )

        assert not result.passed
        assert result.failed == "U2"
        assert "0.10 seconds" in result.reason

    def test_three_pictures_apart_passes_when_the_picture_was_re_timed(self):
        result = cleanup_checks.check_unit(
            unit(pictures=303, recording_seconds=10.0, retimed=True)
        )

        assert result.passed

    def test_four_pictures_apart_fails_even_when_re_timed(self):
        result = cleanup_checks.check_unit(
            unit(pictures=304, recording_seconds=10.0, retimed=True)
        )

        assert not result.passed
        assert result.failed == "U2"

    def test_a_picture_time_more_than_a_tenth_of_a_second_off_is_reported_too(self):
        # U3 states the same agreement in seconds. Its band (0.1 s) is as wide as
        # U2's (2 pictures = 0.067 s), so every U3 failure is a U2 failure as
        # well; both rows are reported, so neither rule can be dropped silently.
        result = cleanup_checks.check_unit(
            unit(pictures=300, recording_seconds=10.11)
        )

        assert not result.passed
        assert result.failures == ("U2", "U3")
        assert result.failed == "U2"
        assert "10.11" in result.reason

    def test_a_recording_time_more_than_a_tenth_off_fails_the_time_rule(self):
        # U3 on its own: a count well inside its band whose recording time is not
        # is still a Clip that disagrees with itself.
        result = cleanup_checks.check_unit(
            unit(pictures=300, recording_seconds=10.11)
        )

        assert "U3" in result.failures
        assert "10.11" in result.reason

    def test_a_recording_time_short_of_its_pictures_fails(self):
        # A file can be wrong in either direction: too few seconds for its
        # pictures is as wrong as too many.
        result = cleanup_checks.check_unit(
            unit(pictures=300, recording_seconds=9.85)
        )

        assert not result.passed
        assert result.failed in ("U2", "U3")

    def test_the_count_is_the_one_through_the_conversion_not_the_files_own(self):
        # A 25 fps source holds 255 pictures and becomes 306 through the day's
        # conversion; 306 over 10.2 seconds agrees with itself and passes. The
        # file's own count is carried for the log and judged by nothing.
        result = cleanup_checks.check_unit(
            unit(pictures=306, own_pictures=255, recording_seconds=10.2)
        )

        assert result.passed


# ---------------------------------------------------------------------------
# U4 - the sound ends with the pictures
# ---------------------------------------------------------------------------

class TestTheSoundEnd:
    """U4: 0 to +21.333 ms passes, +21.333 to +50 ms accepted and noted, above fails."""

    def test_a_sound_that_ends_with_the_pictures_passes(self):
        result = cleanup_checks.check_unit(unit(sound_seconds=10.0))

        assert result.passed
        assert result.note == ""

    def test_one_sound_frame_past_the_pictures_passes(self):
        # 21.333 ms past is the encoder's own tail, and it is still the pass band.
        result = cleanup_checks.check_unit(
            unit(sound_seconds=10.0 + SOUND_FRAME_SECONDS)
        )

        assert result.passed
        assert result.note == ""

    def test_a_sound_end_between_one_and_two_sound_frames_is_noted_not_refused(self):
        # This is where measurement slop starts and a join fault has not yet
        # begun: the file is accepted and the log says the number.
        result = cleanup_checks.check_unit(unit(sound_seconds=10.03))

        assert result.passed
        assert "30.0 ms" in result.note
        assert "accepted" in result.note

    def test_fifty_milliseconds_is_the_last_noted_number(self):
        result = cleanup_checks.check_unit(unit(sound_seconds=10.05))

        assert result.passed
        assert result.note != ""

    def test_more_than_fifty_milliseconds_after_the_pictures_fails(self):
        result = cleanup_checks.check_unit(unit(sound_seconds=10.06))

        assert not result.passed
        assert result.failed == "U4"
        assert "60.0 ms" in result.reason

    def test_a_sound_that_ends_before_the_pictures_fails(self):
        result = cleanup_checks.check_unit(unit(sound_seconds=9.9))

        assert not result.passed
        assert result.failed == "U4"
        assert "before its pictures" in result.reason

    def test_a_clip_with_no_sound_passes(self):
        result = cleanup_checks.check_unit(
            unit(sound=SOUND_ABSENT, sound_seconds=0.0)
        )

        assert result.passed
        assert result.note == ""

    def test_built_silence_passes_when_the_day_note_declares_it(self):
        result = cleanup_checks.check_unit(
            unit(sound=SOUND_BUILT, sound_seconds=10.02, silence_declared=True)
        )

        assert result.passed
        assert "silence" in result.note

    def test_built_silence_without_the_notes_word_is_refused(self):
        # Silence built over rotten bytes is only honest when the note says so.
        result = cleanup_checks.check_unit(
            unit(sound=SOUND_BUILT, sound_seconds=10.0, silence_declared=False)
        )

        assert not result.passed
        assert result.failed == "U4"
        assert "the day note does not say" in result.reason

    def test_the_sound_is_judged_after_the_pictures(self):
        # A rotten sound on a file that also holds no pictures reports the
        # pictures first: there is nothing to put in a day either way.
        result = cleanup_checks.check_unit(
            unit(pictures=0, recording_seconds=0.0, sound_seconds=9.0)
        )

        assert result.failed == "U5"

    def test_half_a_second_appears_nowhere(self):
        # The retired working figure for the day's sound end. One sound frame is
        # the physical bound, so no band in this module may be 0.5 s wide.
        source = Path(cleanup_checks.__file__).read_text(encoding="utf-8")

        assert "0.5" not in source


# ---------------------------------------------------------------------------
# A salvaged piece (S1-S4): a component in its own right, never a comparison
# ---------------------------------------------------------------------------

class TestASalvagedPiece:
    """Clean decode, at least one picture, and agreement with itself.

    The rule that matters most here is the one that is absent: a piece is never
    compared with the stretch it replaced. A 5-second piece cut from a Clip whose
    rot begins at 4.2 seconds is a 4.2-second piece that enters the day, with
    0.8 seconds named as Missing Time.
    """

    def piece(self, **fields):
        """Return a salvaged piece's measured numbers.

        The sound ends with the pictures unless a test says otherwise, which is
        what a healthy piece's two decodes report.
        """
        settings = {
            "pictures": 126,
            "recording_seconds": 4.2,
            "kept_seconds": 4.2,
        }
        settings.update(fields)
        if "sound_seconds" not in settings:
            settings["sound_seconds"] = settings["recording_seconds"]
        return cleanup_checks.PieceMeasurement(**settings)

    def test_a_short_piece_from_a_long_stretch_is_a_success(self):
        # The worked example: 4.2 seconds kept out of a 5-second piece. Its own
        # numbers agree, so it is a clean recording in its own right.
        result = cleanup_checks.check_salvaged_piece(self.piece())

        assert result.passed
        assert result.reason == ""

    def test_a_piece_that_did_not_decode_cleanly_is_refused(self):
        result = cleanup_checks.check_salvaged_piece(
            self.piece(decode_failures=2)
        )

        assert not result.passed
        assert result.failed == "S1"
        assert "did not decode cleanly" in result.reason

    def test_a_piece_that_holds_no_picture_is_refused(self):
        result = cleanup_checks.check_salvaged_piece(
            self.piece(pictures=0, recording_seconds=0.0, kept_seconds=0.0)
        )

        assert not result.passed
        assert result.failed == "S2"

    def test_a_piece_whose_pictures_disagree_with_their_own_length_is_refused(self):
        # 126 pictures over 30 is exactly 4.2 seconds; one frame more of
        # disagreement than that is the piece lying about itself.
        result = cleanup_checks.check_salvaged_piece(
            self.piece(recording_seconds=4.25)
        )

        assert not result.passed
        assert result.failed == "S3"
        assert "one picture frame" in result.reason

    def test_one_picture_frame_of_disagreement_still_passes(self):
        result = cleanup_checks.check_salvaged_piece(
            self.piece(recording_seconds=4.2 + 1 / 30)
        )

        assert result.passed

    def test_the_span_it_kept_must_equal_its_picture_length(self):
        result = cleanup_checks.check_salvaged_piece(
            self.piece(kept_seconds=4.35)
        )

        assert not result.passed
        assert result.failed == "S4"
        assert "0.15 seconds" in result.reason

    def test_the_span_it_kept_within_a_tenth_of_a_second_passes(self):
        result = cleanup_checks.check_salvaged_piece(
            self.piece(kept_seconds=4.29)
        )

        assert result.passed

    def test_a_pieces_sound_is_judged_by_the_usual_band(self):
        result = cleanup_checks.check_salvaged_piece(
            self.piece(sound_seconds=4.2 + 0.08)
        )

        assert not result.passed
        assert result.failed == "S5"

    def test_a_pieces_built_silence_must_be_declared_too(self):
        result = cleanup_checks.check_salvaged_piece(
            self.piece(sound=SOUND_BUILT, sound_seconds=4.2)
        )

        assert not result.passed
        assert result.failed == "S5"

    def test_a_piece_with_built_declared_silence_passes(self):
        result = cleanup_checks.check_salvaged_piece(
            self.piece(
                sound=SOUND_BUILT, sound_seconds=4.2, silence_declared=True
            )
        )

        assert result.passed


# ---------------------------------------------------------------------------
# F1-F5 - the Fixed Copy the cleanup writes before the real name
# ---------------------------------------------------------------------------

class TestAFixedCopy:
    """Count exactly (or within the band when re-encoded), time, sound, name."""

    def copy(self, original=None, **fields):
        """Return a Fixed Copy's measured numbers against its Original's."""
        if original is None:
            original = unit(pictures=300, recording_seconds=10.0)
        settings = {
            "copy": UnitMeasurement(
                pictures=original.pictures,
                recording_seconds=original.recording_seconds,
                own_pictures=original.pictures,
                sound_seconds=original.recording_seconds,
            ),
            "original": original,
            "day_name": "Alif_20260105_230000.mp4",
            "read_name": "Alif_20260105_230000.mp4",
            "readable": True,
        }
        settings.update(fields)
        return cleanup_checks.CopyMeasurement(**settings)

    def test_a_copied_picture_holding_the_same_count_passes(self):
        result = cleanup_checks.check_fixed_copy(self.copy())

        assert result.passed
        assert result.failed == ""
        assert result.reason == ""

    def test_a_copied_picture_one_picture_short_is_refused(self):
        # A copied picture moves the same bytes, so the comparison is exact and
        # has no benign direction: one picture is a real loss.
        search = self.copy()
        short = replace(search.copy, pictures=299)
        result = cleanup_checks.check_fixed_copy(replace(search, copy=short))

        assert not result.passed
        assert result.failed == "F1"
        assert "299 pictures where the Original has 300" in result.reason

    def test_a_copied_picture_one_picture_more_is_refused_too(self):
        search = self.copy()
        more = replace(search.copy, pictures=301)
        result = cleanup_checks.check_fixed_copy(replace(search, copy=more))

        assert not result.passed
        assert result.failed == "F1"

    def test_a_re_encoded_picture_within_two_pictures_passes(self):
        # A re-timed picture is re-encoded onto the day's grid, so its own count
        # legitimately changes; it is compared through the same conversion.
        search = self.copy()
        rebuilt = replace(search.copy, pictures=302, retimed=True)
        result = cleanup_checks.check_fixed_copy(
            replace(search, copy=rebuilt)
        )

        assert result.passed

    def test_a_re_encoded_picture_four_pictures_away_is_refused(self):
        # Three pictures of drift is the allowance a re-timed picture gets; a
        # fourth is a real difference, not the conversion's rounding.
        search = self.copy()
        rebuilt = replace(search.copy, pictures=304, retimed=True)
        result = cleanup_checks.check_fixed_copy(
            replace(search, copy=rebuilt)
        )

        assert not result.passed
        assert result.failed == "F2"

    def test_a_re_timed_copy_without_a_proved_original_count_is_refused(self):
        # A conversion that could not be read left the Original's own count in
        # its place. That is a different basis from the copy's converted count,
        # so even a small disagreement has no proved reference to be admitted
        # against.
        original = unit(
            pictures=176,
            recording_seconds=176 / 30,
            own_pictures=176,
        )
        original = replace(
            original, count_basis=cleanup_checks.COUNT_BASIS_NATIVE
        )
        search = self.copy(original=original)
        rebuilt = replace(search.copy, pictures=180, retimed=True)
        result = cleanup_checks.check_fixed_copy(
            replace(search, copy=rebuilt)
        )

        assert not result.passed
        assert result.failed == "F2"
        assert "conversion" in result.reason
        assert "180" in result.reason
        assert "176" in result.reason

    def test_a_re_timed_copy_whose_own_count_basis_is_unproved_is_refused(self):
        search = self.copy()
        rebuilt = replace(
            search.copy,
            pictures=302,
            retimed=True,
            count_basis=cleanup_checks.COUNT_BASIS_NATIVE,
        )
        result = cleanup_checks.check_fixed_copy(
            replace(search, copy=rebuilt)
        )

        assert not result.passed
        assert result.failed == "F2"
        assert "conversion" in result.reason

    def test_a_copy_whose_picture_time_drifted_past_a_tenth_fails(self):
        search = self.copy()
        shifted = replace(search.copy, recording_seconds=10.2)
        result = cleanup_checks.check_fixed_copy(
            replace(search, copy=shifted)
        )

        assert not result.passed
        assert result.failed == "F3"
        assert "10.20" in result.reason

    def _retimed_copy(self, original_pictures, copy_pictures):
        original = unit(
            pictures=original_pictures,
            recording_seconds=original_pictures / 30,
            retimed=True,
        )
        copy = unit(
            pictures=copy_pictures,
            recording_seconds=copy_pictures / 30,
            retimed=True,
        )
        return cleanup_checks.CopyMeasurement(
            copy=copy,
            original=original,
            day_name="copy.mp4",
            read_name="copy.mp4",
            picture_copied=False,
        )

    def test_a_re_timed_copy_three_pictures_long_passes_at_the_boundary(self):
        # 176 source pictures versus 179 copy pictures is exactly three pictures,
        # 0.1 seconds on the 30-a-second grid, and the boundary is inclusive.
        result = cleanup_checks.check_fixed_copy(self._retimed_copy(176, 179))

        assert result.passed, result.reason
        assert result.failures == ()

    def test_a_re_timed_copy_three_pictures_short_passes_at_the_boundary(self):
        result = cleanup_checks.check_fixed_copy(self._retimed_copy(176, 173))

        assert result.passed, result.reason
        assert result.failures == ()

    def test_a_re_timed_copy_four_pictures_long_fails_f2_and_f3(self):
        result = cleanup_checks.check_fixed_copy(self._retimed_copy(176, 180))

        assert not result.passed
        assert result.failures == ("F2", "F3")

    def test_a_re_timed_copy_four_pictures_short_fails_f2_and_f3(self):
        result = cleanup_checks.check_fixed_copy(self._retimed_copy(176, 172))

        assert not result.passed
        assert result.failures == ("F2", "F3")

    def test_a_re_timed_copy_at_the_boundary_passes_for_a_short_clip_too(self):
        result = cleanup_checks.check_fixed_copy(self._retimed_copy(30, 33))

        assert result.passed, result.reason

    def test_a_re_timed_copy_four_pictures_over_a_short_clip_fails_f2_and_f3(self):
        result = cleanup_checks.check_fixed_copy(self._retimed_copy(30, 34))

        assert not result.passed
        assert result.failures == ("F2", "F3")

    def test_a_copy_read_under_another_name_fails(self):
        result = cleanup_checks.check_fixed_copy(
            self.copy(read_name=".daycleanup-tmp-Alif_20260105_230000.mp4")
        )

        assert not result.passed
        assert result.failed == "F5"
        assert "name" in result.reason

    def test_a_copy_that_cannot_be_read_fails(self):
        result = cleanup_checks.check_fixed_copy(self.copy(readable=False))

        assert not result.passed
        assert result.failed == "F5"
        assert "read" in result.reason

    def test_the_copy_is_judged_by_the_same_sound_band_as_the_unit(self):
        search = self.copy()
        shifted = replace(search.copy, sound_seconds=10.08)
        result = cleanup_checks.check_fixed_copy(
            replace(search, copy=shifted)
        )

        assert not result.passed
        assert result.failed == "F4"

    def test_a_copy_note_says_when_an_accepted_sound_band_was_used(self):
        search = self.copy()
        shifted = replace(search.copy, sound_seconds=10.03)
        result = cleanup_checks.check_fixed_copy(
            replace(search, copy=shifted)
        )

        assert result.passed
        assert "accepted" in result.note


# ---------------------------------------------------------------------------
# D1-D7 - the finished day file
# ---------------------------------------------------------------------------

class TestTheDayFile:
    """Exact count, length, sound, name, coverage floor, and its own accounting."""

    def day(self, **fields):
        """Return a healthy two-Clip merged day's measured numbers.

        Ten and five seconds of pictures from two Clips, joined as one group: 450
        pictures, 15.000 seconds of pictures, and a file that ends exactly one
        sound frame past them, which is the encoder's own tail and the physical
        bound. Every second of the day is accounted for.
        """
        settings = {
            "pictures": 450,
            "file_seconds": 15.0 + SOUND_FRAME_SECONDS,
            "picture_end_seconds": 15.0,
            "pieces": (
                cleanup_checks.PieceVerdict(pictures=300),
                cleanup_checks.PieceVerdict(pictures=150),
            ),
            "groups_joined": 1,
            "recorded_seconds": 15.0,
            "kept_seconds": 15.0,
            "missing_seconds": 0.0,
            "dead_tail_seconds": 0.0,
            "read_name": "Alif_20260105_230000.mp4",
            "final_name": "Alif_20260105_230000.mp4",
        }
        settings.update(fields)
        return cleanup_checks.DayMeasurement(**settings)

    def test_a_healthy_merged_day_passes(self):
        result = cleanup_checks.check_day_file(self.day())

        assert result.passed
        assert result.failures == ()
        assert result.reason == ""
        assert result.note == ""

    def test_a_day_file_missing_one_picture_is_refused_with_no_allowance(self):
        # D2 is exactly zero: the join copies contents, so a difference of one is
        # one picture really lost, and there is no benign direction.
        result = cleanup_checks.check_day_file(self.day(pictures=449))

        assert not result.passed
        assert result.failed == "D2"
        assert "449 pictures where the pieces it was built from have 450" in (
            result.reason
        )

    def test_a_day_file_one_picture_ahead_is_refused_the_same_way(self):
        result = cleanup_checks.check_day_file(self.day(pictures=451))

        assert not result.passed
        assert result.failed == "D2"

    def test_a_piece_that_failed_its_own_check_refuses_the_day(self):
        # D1: the day inherits its pieces' verdicts, it does not re-judge them.
        result = cleanup_checks.check_day_file(
            self.day(
                pieces=(
                    cleanup_checks.PieceVerdict(pictures=300),
                    cleanup_checks.PieceVerdict(pictures=150, passed=False),
                )
            )
        )

        assert not result.passed
        assert result.failed == "D1"

    def test_a_day_file_read_under_its_temporary_name_fails(self):
        result = cleanup_checks.check_day_file(
            self.day(read_name=".daycleanup-tmp-Alif_20260105_230000.mp4")
        )

        assert not result.passed
        assert result.failed == "D5"

    def test_a_day_file_that_cannot_be_read_fails(self):
        result = cleanup_checks.check_day_file(
            self.day(readable=False, read_name="")
        )

        assert not result.passed
        assert result.failed == "D5"

    def test_a_days_length_is_its_pictures_plus_one_sound_frame_per_group(self):
        # Two groups joined, so two sound frames are allowed and no more.
        result = cleanup_checks.check_day_file(
            self.day(
                file_seconds=15.0 + 2 * SOUND_FRAME_SECONDS,
                groups_joined=2,
            )
        )

        assert result.passed

    def test_a_day_file_a_whole_second_past_its_pictures_fails(self):
        result = cleanup_checks.check_day_file(self.day(file_seconds=16.0))

        assert not result.passed
        assert result.failed == "D3"
        assert "16.00 seconds long" in result.reason

    def test_a_day_file_between_the_sound_frame_band_and_fifty_ms_is_noted(self):
        # One group may add 21.333 ms; 30 ms past the pictures is 8.667 ms beyond
        # that, inside the accepted limit.
        result = cleanup_checks.check_day_file(self.day(file_seconds=15.03))

        assert result.passed
        assert "8.7 ms" in result.note

    def test_more_than_fifty_milliseconds_beyond_the_groups_allowance_fails(self):
        result = cleanup_checks.check_day_file(self.day(file_seconds=15.08))

        assert not result.passed
        assert result.failed == "D3"

    def test_the_days_sound_must_end_with_its_pictures_too(self):
        # The file's own length is where its sound ends, and a gross overhang is
        # caught by both the length rule and the sound rule: they measure the same
        # quantity against two bases, and both say no.
        result = cleanup_checks.check_day_file(self.day(file_seconds=15.5))

        assert not result.passed
        assert set(result.failures) == {"D3", "D4"}

    def test_the_sound_rule_is_the_tighter_one_up_to_fifty_milliseconds(self):
        # One group may add 21.333 ms to the day's length and the length rule
        # tolerates up to 50 ms beyond that, but the sound itself may not end more
        # than 50 ms after the pictures. A 60 ms overhang is inside the length
        # rule's allowance and outside the sound rule's band, so the sound rule is
        # what refuses it — which is why both rows exist.
        result = cleanup_checks.check_day_file(self.day(file_seconds=15.06))

        assert not result.passed
        assert result.failures == ("D4",)
        assert "60.0 ms" in result.reason

    def test_a_day_file_that_keeps_less_than_half_the_day_fails_the_floor(self):
        result = cleanup_checks.check_day_file(
            self.day(kept_seconds=7.0, missing_seconds=8.0)
        )

        assert not result.passed
        assert result.failed == "D6"
        assert "less than half" in result.reason

    def test_exactly_half_the_day_passes_the_floor(self):
        # The floor is "at least half", so exactly half is on the passing side and
        # the floor cannot be widened to reach a day a little under it.
        result = cleanup_checks.check_day_file(
            self.day(kept_seconds=7.5, missing_seconds=7.5)
        )

        assert result.passed

    def test_a_little_under_half_fails(self):
        result = cleanup_checks.check_day_file(
            self.day(kept_seconds=7.49, missing_seconds=7.51)
        )

        assert not result.passed
        assert result.failed == "D6"

    def test_the_floor_can_be_lowered_by_a_caller_that_builds_a_short_day(self):
        # A caller that has decided to build a thin day asks for no floor, so the
        # same numbers that fail above pass, and only the floor has changed.
        thin = self.day(kept_seconds=7.0, missing_seconds=8.0)

        assert not cleanup_checks.check_day_file(thin).passed
        result = cleanup_checks.check_day_file(thin, coverage_floor=0.0)

        assert result.passed
        assert "D6" not in result.failures

    def test_the_days_own_numbers_must_add_up(self):
        # Kept + missing + dead tails must equal the recorded span. Here it adds
        # up to 14 seconds against a 15-second day: one second is unaccounted.
        result = cleanup_checks.check_day_file(
            self.day(kept_seconds=14.0, missing_seconds=0.0)
        )

        assert not result.passed
        assert result.failed == "D7"
        assert "against the day's" in result.reason

    def test_a_dead_tail_is_accounted_for_and_is_never_missing_time(self):
        # The recorder stopped at 12 seconds of a 15-second day: three seconds
        # never existed, so they are a dead tail, and the numbers still add up.
        result = cleanup_checks.check_day_file(
            self.day(
                kept_seconds=12.0,
                missing_seconds=0.0,
                dead_tail_seconds=3.0,
            )
        )

        assert result.passed

    def test_the_accounting_allowance_is_one_picture_frame_per_clip(self):
        # Three Clips may drift by one picture frame each, and no more.
        result = cleanup_checks.check_day_file(
            self.day(
                pieces=(
                    cleanup_checks.PieceVerdict(pictures=300),
                    cleanup_checks.PieceVerdict(pictures=100),
                    cleanup_checks.PieceVerdict(pictures=50),
                ),
                pictures=450,
                kept_seconds=15.0 + 3 / 30,
            )
        )

        assert result.passed

    def test_four_picture_frames_of_drift_across_three_clips_fails(self):
        result = cleanup_checks.check_day_file(
            self.day(
                pieces=(
                    cleanup_checks.PieceVerdict(pictures=300),
                    cleanup_checks.PieceVerdict(pictures=100),
                    cleanup_checks.PieceVerdict(pictures=50),
                ),
                pictures=450,
                kept_seconds=15.0 + 4 / 30,
            )
        )

        assert not result.passed
        assert result.failed == "D7"

    def test_a_copied_single_clip_day_is_not_judged_by_the_grid_length(self):
        # A copied picture keeps its own frame rate, so a 59.94 fps single-Clip
        # day is not 450 pictures over 30; only its sound rule bounds it.
        result = cleanup_checks.check_day_file(
            self.day(
                pictures=450,
                file_seconds=15.05,
                picture_end_seconds=15.03,
                merged=False,
                groups_joined=0,
            )
        )

        assert result.passed


# ---------------------------------------------------------------------------
# U6 - a failing check is measured once more, and the second result decides
# ---------------------------------------------------------------------------

class TestMeasureTwice:
    """One bad reading must not cost a good piece; two bad readings decide it."""

    def readings(self, *measurements):
        """Return a measure callable answering each measurement in turn, then None."""
        answers = list(measurements)

        def measure():
            return answers.pop(0) if answers else None

        return measure

    def test_a_passing_first_reading_costs_no_second(self):
        measure = self.readings(unit(pictures=300, recording_seconds=10.0))

        result = cleanup_checks.measure_twice(
            measure, cleanup_checks.check_unit
        )

        assert result.passed
        assert result.measurements_taken == 1

    def test_a_failing_first_reading_is_measured_again(self):
        measure = self.readings(
            unit(pictures=360, recording_seconds=10.0),
            unit(pictures=300, recording_seconds=10.0),
        )

        result = cleanup_checks.measure_twice(
            measure, cleanup_checks.check_unit
        )

        assert result.passed
        assert result.measurements_taken == 2

    def test_a_second_failure_decides_and_the_piece_is_dropped(self):
        measure = self.readings(
            unit(pictures=360, recording_seconds=10.0),
            unit(pictures=361, recording_seconds=10.0),
        )

        result = cleanup_checks.measure_twice(
            measure, cleanup_checks.check_unit
        )

        assert not result.passed
        assert result.failed == "U2"
        assert result.measurements_taken == 2

    def test_a_reading_that_could_not_be_taken_is_measured_again(self):
        measure = self.readings(None, unit(pictures=300, recording_seconds=10.0))

        result = cleanup_checks.measure_twice(
            measure, cleanup_checks.check_unit
        )

        assert result.passed
        assert result.measurements_taken == 2

    def test_a_decode_that_cannot_be_taken_twice_is_refused_by_the_decode_rule(self):
        measure = self.readings(None, None)

        result = cleanup_checks.measure_twice(
            measure, cleanup_checks.check_unit
        )

        assert not result.passed
        assert result.failed == "U1"
        assert "read at all" in result.reason

    def test_the_second_reading_is_the_one_carried_forward(self):
        # Whatever enters the day must be the numbers the passing reading
        # produced, never the first reading's.
        measure = self.readings(
            unit(pictures=360, recording_seconds=10.0),
            unit(pictures=299, recording_seconds=10.0),
        )

        result = cleanup_checks.measure_twice(
            measure, cleanup_checks.check_unit
        )

        assert result.passed
        assert result.measurement.pictures == 299


# ---------------------------------------------------------------------------
# Missing Time, and the dead tail that is never Missing Time
# ---------------------------------------------------------------------------

class TestMissingTime:
    """The recorded span of every dropped piece, summed.

    A dead tail — where the recorder stopped — is a different fact and is never
    Missing Time: nothing after that moment ever existed.
    """

    def test_a_dropped_piece_contributes_its_recorded_span(self):
        dropped = (
            cleanup_checks.DroppedPiece(
                name="Alif_260105_230000.mp4", recorded_seconds=5.0
            ),
            cleanup_checks.DroppedPiece(
                name="Alif_260105_233000.mp4", recorded_seconds=0.8
            ),
        )

        assert cleanup_checks.missing_time_seconds(dropped) == 5.8

    def test_nothing_dropped_is_no_missing_time(self):
        assert cleanup_checks.missing_time_seconds(()) == 0.0

    def test_a_dead_tail_is_not_missing_time(self):
        # The recorder stopped after twelve seconds of a fifteen-second day. The
        # three seconds never existed, so they are a dead tail, and a piece
        # dropped out of the twelve seconds that do exist is the only Missing
        # Time.
        dropped = (
            cleanup_checks.DroppedPiece(
                name="Alif_260105_230000.mp4", recorded_seconds=0.8
            ),
        )

        assert cleanup_checks.missing_time_seconds(dropped) == 0.8
        day = cleanup_checks.DayMeasurement(
            pictures=360,
            file_seconds=12.021333,
            picture_end_seconds=12.0,
            pieces=(cleanup_checks.PieceVerdict(pictures=360),),
            groups_joined=1,
            recorded_seconds=15.0,
            kept_seconds=12.0,
            missing_seconds=0.8,
            dead_tail_seconds=2.2,
            read_name="Alif_20260105_230000.mp4",
            final_name="Alif_20260105_230000.mp4",
        )
        assert cleanup_checks.check_day_file(day).passed

    def test_a_dropped_piece_that_made_the_day_fail_the_floor_still_counts(self):
        # Losing more than half the day means no day file at all, and the pieces
        # that were dropped are still owed as Missing Time.
        dropped = (
            cleanup_checks.DroppedPiece(
                name="Alif_260105_230000.mp4", recorded_seconds=9.0
            ),
        )
        day = cleanup_checks.DayMeasurement(
            pictures=180,
            file_seconds=6.0,
            picture_end_seconds=6.0,
            pieces=(cleanup_checks.PieceVerdict(pictures=180),),
            groups_joined=1,
            recorded_seconds=15.0,
            kept_seconds=6.0,
            missing_seconds=cleanup_checks.missing_time_seconds(dropped),
            dead_tail_seconds=0.0,
            read_name="Alif_20260105_230000.mp4",
            final_name="Alif_20260105_230000.mp4",
        )

        result = cleanup_checks.check_day_file(day)

        assert not result.passed
        assert result.failed == "D6"


class TestTheDaysArithmetic:
    """The one body of arithmetic that says a short day is still a good day."""

    def test_a_piece_that_enters_is_never_missing_time(self):
        candidate = cleanup_checks.admit(
            "a.mp4",
            10.0,
            lambda: unit(pictures=300, recording_seconds=10.0),
            cleanup_checks.check_unit,
        )

        assert candidate.entered
        assert candidate.dropped is None
        assert cleanup_checks.missing_time_of((candidate,)) == 0.0

    def test_a_piece_that_fails_twice_becomes_its_recorded_span_of_missing_time(self):
        readings = [
            unit(pictures=360, recording_seconds=10.0),
            unit(pictures=361, recording_seconds=10.0),
        ]
        candidate = cleanup_checks.admit(
            "a.mp4",
            10.0,
            lambda: readings.pop(0),
            cleanup_checks.check_unit,
        )

        assert not candidate.entered
        assert candidate.measurements_taken == 2
        assert cleanup_checks.missing_time_of((candidate,)) == 10.0

    def test_a_good_piece_beside_a_dropped_one_is_only_the_dropped_one_owed(self):
        good = cleanup_checks.admit(
            "good.mp4",
            10.0,
            lambda: unit(pictures=300, recording_seconds=10.0),
            cleanup_checks.check_unit,
        )
        bad = cleanup_checks.admit(
            "bad.mp4",
            5.0,
            lambda: unit(pictures=180, recording_seconds=5.0, decode_failures=1),
            cleanup_checks.check_unit,
        )

        assert cleanup_checks.missing_time_of((good, bad)) == 5.0

    def test_a_piece_whose_picture_could_not_be_measured_is_owed_too(self):
        candidate = cleanup_checks.admit(
            "gone.mp4", 4.2, lambda: None, cleanup_checks.check_unit
        )

        assert not candidate.entered
        assert candidate.verdict.failed == "U1"
        assert cleanup_checks.missing_time_of((candidate,)) == 4.2

    def test_the_worked_example_from_the_spec(self):
        # A 5-second piece cut from a Clip whose rot starts at 4.2 seconds is a
        # 4.2-second piece that enters the day, with 0.8 seconds of Missing Time
        # named beside it. The day's numbers then add up exactly.
        dropped = (cleanup_checks.DroppedPiece("a.mp4", recorded_seconds=0.8),)

        accounting = cleanup_checks.day_accounting(
            kept_pictures=126, dropped=dropped, recorded_seconds=5.0
        )

        assert accounting.kept_seconds == 4.2
        assert accounting.missing_seconds == 0.8
        assert accounting.dead_tail_seconds == 0.0
        assert accounting.unaccounted_seconds == 0.0

    def test_a_dead_tail_closes_the_sum_where_nothing_was_dropped(self):
        # The recorder stopped at the end of a short Clip: nothing is missing,
        # and the day's recorded span is the whole Clip.
        accounting = cleanup_checks.day_accounting(
            kept_pictures=150, dropped=(), recorded_seconds=5.0
        )

        assert accounting.accounted_seconds == 5.0
        assert accounting.missing_seconds == 0.0

    def test_a_day_explained_by_its_numbers_passes_the_accounting_rule(self):
        dropped = (cleanup_checks.DroppedPiece("a.mp4", recorded_seconds=0.8),)
        accounting = cleanup_checks.day_accounting(
            kept_pictures=126, dropped=dropped, recorded_seconds=5.0
        )

        day = cleanup_checks.DayMeasurement(
            pictures=126,
            file_seconds=4.2 + SOUND_FRAME_SECONDS,
            picture_end_seconds=4.2,
            pieces=(cleanup_checks.PieceVerdict(pictures=126),),
            groups_joined=1,
            recorded_seconds=accounting.recorded_seconds,
            kept_seconds=accounting.kept_seconds,
            missing_seconds=accounting.missing_seconds,
            dead_tail_seconds=accounting.dead_tail_seconds,
            read_name="Alif_20260105_230000.mp4",
            final_name="Alif_20260105_230000.mp4",
        )

        assert cleanup_checks.check_day_file(day).passed


# ---------------------------------------------------------------------------
# The one adapter that runs a tool
# ---------------------------------------------------------------------------

class FakeTool:
    """Stands in for the recording tool, answering the three decodes by hand.

    ``pictures`` is ``(own_count, own_seconds)``, ``converted`` is the count
    through the day's conversion (or ``None`` for a conversion that cannot be
    read), and ``sound`` is ``(return_code, microseconds)``. Every command is
    kept, so a test can prove which decodes were asked for and that no picture
    command ever answers for the sound.
    """

    def __init__(self, pictures=(300, 10.0), converted=None, sound=(0, 10_000_000)):
        self.pictures = pictures
        self.converted = converted
        self.sound = sound
        self.commands = []

    def __call__(self, command):
        self.commands.append(list(command))
        if "-show_entries" in command:
            seconds = self.pictures[1]
            return test_seam.LegacyCommandOutcome(
                0,
                "stream|index=0|codec_type=video|time_base=1/1000000|"
                "start_pts=0|start_time=0.000000|"
                f"duration_ts={int(seconds * 1_000_000)}|duration={seconds:.6f}\n"
                "stream|index=1|codec_type=audio|time_base=1/1000000|"
                "start_pts=0|start_time=0.000000|"
                f"duration_ts={int(seconds * 1_000_000)}|duration={seconds:.6f}\n"
                f"format|start_time=0.000000|duration={seconds:.6f}\n",
            )
        if "-vn" in command:
            return_code, microseconds = self.sound
            if microseconds is None:
                return test_seam.LegacyCommandOutcome(
                    return_code,
                    "out_time_us=N/A\nout_time_ms=N/A\nprogress=end\n",
                )
            return test_seam.LegacyCommandOutcome(
                return_code,
                f"out_time_us={microseconds}\nout_time_ms=N/A\nprogress=end\n",
            )

        if "-vf" in command:
            count = self.converted
            if count is None:
                return test_seam.LegacyCommandOutcome(1, "cannot open the input")
            return test_seam.LegacyCommandOutcome(
                0, f"frame={count}\nout_time_us=0\nprogress=end\n"
            )

        frames, seconds = self.pictures
        return test_seam.LegacyCommandOutcome(
            0,
            f"frame={frames}\nout_time_us={int(seconds * 1_000_000)}\n"
            f"progress=end\n",
        )


class TestMeasuringAFile:
    """The adapter asks the engine's own commands and reads its own parsers."""

    def test_a_healthy_file_is_measured_through_the_days_conversion(self):
        # A 25 fps source holds 255 pictures and becomes 306 through the day's
        # conversion: the measured unit carries both, and claims the converted one.
        tool = FakeTool(pictures=(255, 10.2), converted=306, sound=(0, 10_200_000))

        measured = cleanup_checks.measure_file("ffmpeg", "a.mp4", tool)

        assert measured.pictures == 306
        assert measured.own_pictures == 255
        assert measured.recording_seconds == 10.2
        assert measured.sound == cleanup_checks.SOUND_KEPT

    def test_every_decode_is_its_own_command(self):
        tool = FakeTool()

        cleanup_checks.measure_file("ffmpeg", "a.mp4", tool)

        # The picture's own count, its count through the conversion, the sound
        # alone, and the header read that puts both ends on one presentation
        # clock: four processes, because one report must never answer for
        # another stream or for the presentation offset.
        assert len(tool.commands) == 4
        sound_command = tool.commands[2]
        assert "-vn" in sound_command
        assert "0:a:0?" in sound_command
        assert "-show_entries" in tool.commands[3]
        for command in tool.commands[:2]:
            assert "0:v:0" in command
            assert "-vn" not in command

    def test_a_conversion_that_cannot_be_read_leaves_the_files_own_count(self):
        tool = FakeTool(pictures=(300, 10.0), converted=None, sound=(0, 10_000_000))

        measured = cleanup_checks.measure_file("ffmpeg", "a.mp4", tool)

        assert measured.pictures == 300
        # The number stands in for display and reports, but its basis is the
        # file's own count, not the day's conversion: no check may treat it as
        # a proved conversion reference.
        assert measured.count_basis == cleanup_checks.COUNT_BASIS_NATIVE
        assert not measured.picture_count_proved

    def test_a_measured_conversion_is_marked_as_the_count_basis(self):
        tool = FakeTool(pictures=(255, 10.2), converted=306, sound=(0, 10_200_000))

        measured = cleanup_checks.measure_file("ffmpeg", "a.mp4", tool)

        assert measured.pictures == 306
        assert measured.own_pictures == 255
        assert measured.count_basis == cleanup_checks.COUNT_BASIS_CONVERTED
        assert measured.picture_count_proved

    def test_a_file_that_cannot_be_read_is_no_measurement(self):
        class Unreadable(FakeTool):
            def __call__(self, command):
                self.commands.append(list(command))
                return test_seam.LegacyCommandOutcome(1, "moov atom not found")

        assert cleanup_checks.measure_file("ffmpeg", "a.mp4", Unreadable()) is None

    def test_a_tool_that_cannot_be_started_is_no_measurement(self):
        def exploding(command):
            raise OSError("no such program")

        assert cleanup_checks.measure_file("ffmpeg", "a.mp4", exploding) is None

    def test_empty_sound_is_read_as_absent_and_may_enter_a_day(self):
        tool = FakeTool(sound=(0, None))

        measured = cleanup_checks.measure_file("ffmpeg", "a.mp4", tool)

        assert measured.sound == cleanup_checks.SOUND_ABSENT
        assert cleanup_checks.check_unit(measured).passed

    def test_a_file_with_no_sound_stream_is_absent_too(self):
        tool = FakeTool(sound=(-22, None))

        measured = cleanup_checks.measure_file("ffmpeg", "a.mp4", tool)

        assert measured.sound == cleanup_checks.SOUND_ABSENT

    def test_corrupt_sound_is_broken_and_is_refused(self):
        tool = FakeTool(sound=(69, 5_080_000))

        measured = cleanup_checks.measure_file("ffmpeg", "a.mp4", tool)

        assert measured.sound == cleanup_checks.SOUND_BROKEN
        verdict = cleanup_checks.check_unit(measured)
        assert not verdict.passed
        assert verdict.failed == "U4"
        assert "corrupt" in verdict.reason

    def test_built_silence_is_carried_with_whether_the_note_declares_it(self):
        tool = FakeTool(sound=(69, 0))

        measured = cleanup_checks.measure_file(
            "ffmpeg", "a.mp4", tool, silence_built=True, silence_declared=True
        )

        assert measured.sound == cleanup_checks.SOUND_BUILT
        assert measured.silence_declared


# ---------------------------------------------------------------------------
# The two facts about a length that must never be confused
# ---------------------------------------------------------------------------

class TestALengthIsAPictureCount:
    """A progress report's end time is never a length; a length is its count ÷ 30."""

    def test_the_picture_length_is_the_count_over_thirty_not_the_reported_end(self):
        # The 25 fps source from the probe: 10.17 seconds of picture, 255 pictures
        # in itself, 306 through the day's conversion. Its count's length is
        # 10.2 seconds, which is not where its decode said its timeline ends.
        measured = unit(
            pictures=306, own_pictures=255, recording_seconds=10.17
        )

        assert measured.picture_seconds == 306 / 30
        assert measured.picture_seconds != measured.recording_seconds

    def test_a_files_count_is_never_its_own_recorded_time_times_thirty(self):
        # A source that reports a long timeline but holds few pictures: the count
        # must be the decoded one, never the length projected onto the grid.
        tool = FakeTool(pictures=(7, 30.0), converted=9, sound=(0, 30_000_000))

        measured = cleanup_checks.measure_file("ffmpeg", "a.mp4", tool)

        assert measured.pictures == 9
        assert measured.pictures != round(30.0 * 30)

    def test_the_day_file_is_counted_as_it_is(self):
        # A day file is compared with the sum of its pieces' counts through the
        # conversion, and the day file itself is decoded as it is: nothing here
        # converts the day file's count a second time.
        source = Path(cleanup_checks.__file__).read_text(encoding="utf-8")

        assert "converted_frames" not in source
    def test_the_day_file_is_counted_as_it_is(self):
        # A day file is compared with the sum of its pieces' counts through the
        # conversion, and the day file itself is decoded as it is: nothing here
        # converts the day file's count a second time.
        source = Path(cleanup_checks.__file__).read_text(encoding="utf-8")

        assert "converted_frames" not in source


# ---------------------------------------------------------------------------
# One run of the real tool, on a synthetic Clip
# ---------------------------------------------------------------------------

REAL_TOOL = shutil.which("ffmpeg")
needs_the_real_tool = pytest.mark.skipif(
    REAL_TOOL is None,
    reason="ffmpeg is not on this machine's PATH; skipping the real decode check.",
)


def make_synthetic_clip(path, rate=25, seconds=2):
    """Write a tiny Clip with a picture and a sound, at *rate* frames a second."""
    subprocess.run(
        [
            REAL_TOOL, "-v", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc=size=320x240:rate={rate}:duration={seconds}",
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={seconds}",
            "-c:v", "libx264", "-preset", "ultrafast",
            "-c:a", "aac", "-shortest",
            path,
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


@needs_the_real_tool
def test_a_real_file_is_measured_by_decoding_it_and_passes_its_own_check(tmp_path):
    # A 25 fps, two-second Clip holds fifty pictures in itself and becomes sixty
    # through the day's 30-a-second conversion. Both numbers are real decodes, so
    # this proves the adapter end to end: the commands, the parsers, and the
    # agreement between a real file and the check.
    path = str(tmp_path / "clip.mp4")
    make_synthetic_clip(path, rate=25, seconds=2)

    measured = cleanup_checks.measure_file(REAL_TOOL, path)

    assert measured is not None
    assert measured.own_pictures == 50
    assert measured.pictures == 60
    assert not measured.damaged
    assert 1.9 <= measured.recording_seconds <= 2.1
    verdict = cleanup_checks.check_unit(measured)
    assert verdict.passed, verdict.reason


@needs_the_real_tool
def test_a_real_file_with_rotten_bytes_is_refused_by_the_decode_rule(tmp_path):
    # The damage detector is what this proves: the tool decodes every picture it
    # can and finishes the job, and only its exit status says a region was lost.
    # Without the detector this same file exits 0 and passes for a whole one.
    path = str(tmp_path / "clip.mp4")
    make_synthetic_clip(path, rate=30, seconds=2)
    bytes_ = bytearray(Path(path).read_bytes())
    start = int(len(bytes_) * 0.4)
    for index in range(start, min(start + 4000, len(bytes_))):
        bytes_[index] = 0xAB
    rotten = str(tmp_path / "rotten.mp4")
    Path(rotten).write_bytes(bytes(bytes_))

    measured = cleanup_checks.measure_file(REAL_TOOL, rotten)

    assert measured is not None
    assert measured.damaged
    verdict = cleanup_checks.check_unit(measured)
    assert not verdict.passed
    assert verdict.failed == "U1"


@needs_the_real_tool
def test_a_real_file_whose_index_was_never_written_is_no_measurement(tmp_path):
    # Family A: the picture bytes are there and the map to them is not, so the
    # tool cannot open the file at all. Nothing may be counted, and nothing
    # raises.
    path = str(tmp_path / "clip.mp4")
    make_synthetic_clip(path, rate=30, seconds=2)
    size = Path(path).stat().st_size
    cut = str(tmp_path / "cut.mp4")
    Path(cut).write_bytes(Path(path).read_bytes()[: size // 2])

    assert cleanup_checks.measure_file(REAL_TOOL, cut) is None


class TestMeasuringTheOtherFiles:
    """The three remaining adapters, each over the same fake tool."""

    def pieces(self, *counts):
        return tuple(cleanup_checks.PieceVerdict(pictures=c) for c in counts)

    def test_a_salvaged_piece_is_measured_with_the_span_the_cut_kept(self):
        tool = FakeTool(pictures=(126, 4.2), converted=126, sound=(0, 4_200_000))

        measured = cleanup_checks.measure_salvaged_piece(
            "ffmpeg", "piece.mp4", tool, kept_seconds=4.2
        )

        assert measured.pictures == 126
        assert measured.kept_seconds == 4.2
        assert cleanup_checks.check_salvaged_piece(measured).passed

    def test_a_salvaged_piece_that_could_not_be_read_is_no_measurement(self):
        class Unreadable(FakeTool):
            def __call__(self, command):
                return test_seam.LegacyCommandOutcome(1, "moov atom not found")

        assert cleanup_checks.measure_salvaged_piece(
            "ffmpeg", "piece.mp4", Unreadable(), kept_seconds=4.2
        ) is None

    def test_a_fixed_copy_is_measured_beside_its_original(self):
        tool = FakeTool(pictures=(300, 10.0), converted=300, sound=(0, 10_000_000))

        measured = cleanup_checks.measure_fixed_copy(
            "ffmpeg",
            "copy.mp4",
            "original.mp4",
            tool,
            day_name="Alif_20260105_230000.mp4",
            picture_copied=True,
        )

        assert measured.copy.pictures == 300
        assert measured.original.pictures == 300
        # The copy was read under the name it really has, so it cannot pass the
        # name rule yet: only a copy read under the day file's name may take it.
        assert measured.read_name == "copy.mp4"
        assert measured.day_name == "Alif_20260105_230000.mp4"

    def test_a_fixed_copy_that_cannot_be_closed_is_no_measurement(self):
        class OnlyTheOriginal(FakeTool):
            def __call__(self, command):
                self.commands.append(list(command))
                return test_seam.LegacyCommandOutcome(1, "cannot open the input")

        assert cleanup_checks.measure_fixed_copy(
            "ffmpeg",
            "copy.mp4",
            "original.mp4",
            OnlyTheOriginal(),
            day_name="Alif_20260105_230000.mp4",
        ) is None

    def test_an_original_already_measured_is_not_measured_again(self):
        # The health read always holds the Original's numbers, so the copy check
        # takes them rather than asking the tool about the same Clip a second
        # time: four processes for the copy, and none for the Original.
        tool = FakeTool(pictures=(300, 10.0), converted=300, sound=(0, 10_000_000))
        original = cleanup_checks.measure_file("ffmpeg", "original.mp4", tool)
        tool.commands.clear()

        measured = cleanup_checks.measure_fixed_copy(
            "ffmpeg",
            "copy.mp4",
            "original.mp4",
            tool,
            day_name="copy.mp4",
            original=original,
        )

        assert measured.original is original
        assert len(tool.commands) == 4

    def test_a_day_file_is_counted_through_the_days_conversion(self):
        # The day is compared with the sum of its copies' converted counts, so it
        # is asked the same conversion: a copying join's seam timestamps can hide
        # pictures from a bare decode while every copy's picture is still there
        # (measured: 3,782 bare against 3,786 converted, the exact copy sum).
        tool = FakeTool(pictures=(450, 15.0), sound=(0, 15_021_333))

        measured = cleanup_checks.measure_day_file(
            "ffmpeg",
            "Alif_20260105_230000.mp4",
            tool,
            pieces=self.pieces(300, 150),
            groups_joined=1,
            recorded_seconds=15.0,
            kept_seconds=15.0,
        )

        assert measured.pictures == 450
        assert any("-vf" in command for command in tool.commands)
        assert cleanup_checks.check_day_file(measured).passed

    def test_a_day_file_that_cannot_be_read_is_answered_as_unreadable(self):
        # Not "no measurement": the day's own name rule is what has to report
        # this, and it needs a measurement to say that nothing could be read.
        class Unreadable(FakeTool):
            def __call__(self, command):
                return test_seam.LegacyCommandOutcome(1, "moov atom not found")

        measured = cleanup_checks.measure_day_file(
            "ffmpeg",
            "day.mp4",
            Unreadable(),
            pieces=self.pieces(300),
            groups_joined=1,
            recorded_seconds=10.0,
            kept_seconds=10.0,
        )

        assert measured is not None
        assert not measured.readable
        verdict = cleanup_checks.check_day_file(measured)
        assert not verdict.passed
        assert verdict.failed == "D5"
