"""Destination checks seam for the legacy sorter.

Ticket 01 establishes the plan and the single blocking seam. Ticket 03 fills
this module with read-only Windows destination checks and returns blockers that
the one summary renderer shows generically.
"""

from typing import Tuple

from core.legacy_plan import Blocker, LegacyPlan


def check_destination_plan(plan: LegacyPlan) -> Tuple[Blocker, ...]:
    """Return every destination problem for *plan*; ticket 03 extends this."""
    return ()
