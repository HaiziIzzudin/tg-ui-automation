"""Readiness and run report objects for the manual Android cleanup."""

from dataclasses import dataclass
from typing import Tuple

EXIT_COMPLETE = 0
EXIT_STOPPED = 1
EXIT_BAD_INPUT = 2


@dataclass(frozen=True)
class ReadinessReport:
    """Console-only answer to whether one checked scope is ready."""

    ready: bool
    lines: Tuple[str, ...]
    problem: str = ""

    @property
    def exit_code(self) -> int:
        return EXIT_COMPLETE if self.ready else EXIT_STOPPED

    @property
    def ending(self) -> str:
        if self.ready:
            return "Ready to clean."
        return "Not ready to clean; see the lines above."


@dataclass(frozen=True)
class RunReport:
    """The outcome of one manual run, ending with one clear sentence."""

    exit_code: int
    lines: Tuple[str, ...] = ()
    ending: str = ""

    @property
    def complete(self) -> bool:
        return self.exit_code == EXIT_COMPLETE
