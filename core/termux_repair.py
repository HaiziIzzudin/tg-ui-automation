"""Extension point for the Android index-repair capability slice.

Ticket 05 only supplies the boundary: readiness asks this object instead of the
Windows mandatory bundled tool, and the healing ladder asks whether an index
rebuild can be attempted.  Until a proved native tool is configured, rebuild
is disabled and a Clip that might need it is left unfinished without a
permanent verdict.  Ticket 07 owns the full repair behaviour.
"""

from dataclasses import dataclass
from typing import Tuple


@dataclass(frozen=True)
class RepairReadiness:
    ready: bool
    lines: Tuple[str, ...] = ()
    problem: str = ""
    rebuild_available: bool = False


class DisabledIndexRepair:
    """Default Android repair capability: no index rebuild is available."""

    readiness_line = (
        "Index rebuild: disabled; other supported repair steps are available."
    )

    def check_readiness(self) -> RepairReadiness:
        return RepairReadiness(
            ready=True,
            lines=(self.readiness_line,),
            problem="",
            rebuild_available=False,
        )

    def can_rebuild(self) -> bool:
        return False


class RepairCapability:
    """Protocol-like base for a later proved native index-repair extension."""

    readiness_line = ""

    def check_readiness(self) -> RepairReadiness:
        raise NotImplementedError

    def can_rebuild(self) -> bool:
        raise NotImplementedError
