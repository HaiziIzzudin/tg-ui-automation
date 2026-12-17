"""Shared accessors for the two explicit Cleanup outcome shapes.

Every production command returns a :class:`bounded_capture.CapturedOutcome`.
The only other accepted shape is :class:`test_seam.LegacyCommandOutcome`, the
explicit test-only seam. A plain object with an ``output`` attribute is refused
so no alternate can silently select full-text parsing.
"""

from . import bounded_capture
from .test_seam import LegacyCommandOutcome


_OUTCOME_MESSAGE = (
    "a Cleanup tool outcome must be a bounded capture, or an explicit "
    "test-seam legacy outcome"
)


def is_captured(outcome) -> bool:
    return isinstance(outcome, bounded_capture.CapturedOutcome)


def is_legacy(outcome) -> bool:
    return isinstance(outcome, LegacyCommandOutcome)


def require_known(outcome):
    if not (is_captured(outcome) or is_legacy(outcome)):
        raise TypeError(_OUTCOME_MESSAGE)
    return outcome


def outcome_diagnostic(outcome) -> str:
    require_known(outcome)
    if is_captured(outcome):
        return outcome.diagnostic
    return outcome.output or ""


def outcome_return_code(outcome) -> int:
    require_known(outcome)
    return int(outcome.return_code)


def outcome_feed_complete(outcome) -> bool:
    require_known(outcome)
    if is_captured(outcome):
        return bool(outcome.feed_complete)
    return True


def outcome_read_error(outcome) -> str:
    require_known(outcome)
    if is_captured(outcome):
        return str(outcome.read_error or "")
    return ""


def outcome_succeeded(outcome) -> bool:
    return outcome_return_code(outcome) == 0 and outcome_feed_complete(outcome)


def outcome_facts(outcome):
    require_known(outcome)
    if is_captured(outcome):
        return outcome.facts
    return None


def legacy_output(outcome) -> str:
    """Return the test-seam output, refusing anything else."""
    if not is_legacy(outcome):
        raise TypeError(_OUTCOME_MESSAGE)
    return outcome.output or ""
