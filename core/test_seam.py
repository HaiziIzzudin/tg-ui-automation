"""Explicit test-only seam for the retired full-text command runner.

Production Cleanup routes never import or call this module. Every real route
drains through :mod:`core.bounded_capture`; this seam exists only so tests can
inject one complete output string and exercise the old parsing answers. An
ordinary object with an ``output`` attribute is not accepted as an outcome.
"""

import subprocess
from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True)
class LegacyCommandOutcome:
    """A test-injected command result holding the whole output as one string."""

    return_code: int
    output: str


def run_legacy_command(command: Sequence[str]) -> LegacyCommandOutcome:
    """Run *command* and collect all its output for an explicit test runner.

    This is the only full-text runner left, clearly separated from production
    code. No Cleanup default selects it.
    """
    completed = subprocess.run(
        list(command),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return LegacyCommandOutcome(
        return_code=completed.returncode,
        output=completed.stdout or "",
    )
