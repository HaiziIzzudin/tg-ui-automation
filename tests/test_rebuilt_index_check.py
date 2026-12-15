"""Tests for the check a rebuilt picture index has to pass.

A rebuild is admitted only if it opens, decodes with zero failures, and its
pictures sit within the unit tolerance of its own span. Those are the same
picture rows a Clip is judged by (U1, U2, U3, U5), and the check exists on its own
so a rebuild can be judged without judging its sound: the sound of a rebuilt Clip
is treated by the day's own steps, exactly as a healthy Clip's is.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import cleanup_checks

from test_cleanup_checks import unit


class TestARebuiltIndexIsJudgedOnItsOwnPictures:
    """U1, U2, U3 and U5 decide; the sound is somebody else's question."""

    def test_a_clean_rebuild_passes(self):
        verdict = cleanup_checks.check_rebuilt_index(
            unit(pictures=300, recording_seconds=10.0)
        )

        assert verdict.passed is True
        assert verdict.failures == ()

    def test_a_rebuild_that_will_not_decode_is_refused(self):
        verdict = cleanup_checks.check_rebuilt_index(
            unit(pictures=300, recording_seconds=10.0, decode_failures=1)
        )

        assert verdict.passed is False
        assert verdict.failed == "U1"
        assert "did not decode cleanly" in verdict.reason

    def test_a_rebuild_that_holds_no_picture_is_refused(self):
        verdict = cleanup_checks.check_rebuilt_index(
            unit(pictures=0, recording_seconds=0.0)
        )

        assert verdict.passed is False
        assert verdict.failed == "U5"

    def test_pictures_outside_the_unit_tolerance_of_their_own_span_are_refused(self):
        # Ten seconds of recording, but the rebuilt file holds nine: a whole
        # second of pictures is missing, far past the two-picture band.
        verdict = cleanup_checks.check_rebuilt_index(
            unit(pictures=270, recording_seconds=10.0, own_pictures=270)
        )

        assert verdict.passed is False
        assert "U2" in verdict.failures

    def test_pictures_inside_the_tolerance_are_accepted(self):
        # 301 pictures against ten seconds is one picture over, inside the band.
        verdict = cleanup_checks.check_rebuilt_index(
            unit(pictures=301, recording_seconds=10.0)
        )

        assert verdict.passed is True

    def test_a_rotten_sound_alone_does_not_refuse_a_rebuild(self):
        # The picture is the index's question; the sound was never re-encoded and
        # is treated exactly as a healthy Clip's sound is.
        verdict = cleanup_checks.check_rebuilt_index(
            unit(
                pictures=300,
                recording_seconds=10.0,
                sound=cleanup_checks.SOUND_BROKEN,
                sound_seconds=0.0,
            )
        )

        assert verdict.passed is True
        assert verdict.failures == ()
