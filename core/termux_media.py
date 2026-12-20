"""Android media tool execution seam with an inherited folder lock lease.

Ticket 03 supplies the real owned child-process runner and ticket 04 the real
tool proofs. Until then both default handlers fail closed.
"""

from dataclasses import dataclass
from typing import Optional, Protocol, Sequence, Tuple, runtime_checkable

from .termux_storage import FolderLease


@dataclass(frozen=True)
class ToolReadiness:
    ready: bool
    lines: Tuple[str, ...]
    problem: str = ""


@dataclass(frozen=True)
class ToolResult:
    return_code: int
    output: str = ""
    problem: str = ""


class ToolUnavailable(RuntimeError):
    """The Android tool execution handler has not been supplied yet."""


@runtime_checkable
class ToolRunner(Protocol):
    def prove_ready(self, settings, *, lease: Optional[FolderLease] = None) -> ToolReadiness:
        """Prove the selected tools with bounded generated checks."""

    def run(
        self,
        command: Sequence[str],
        *,
        lease: Optional[FolderLease] = None,
        deadline_seconds: Optional[float] = None,
        watch_progress: bool = False,
    ) -> ToolResult:
        """Run one owned tool invocation while the folder lease stays held."""


UNAVAILABLE_TOOL_LINE = (
    "Media tools: not checked yet; Android tool checks are not available yet."
)
UNAVAILABLE_TOOL_PROBLEM = (
    "the media tools are not ready (see the lines above); nothing was changed"
)


class UnavailableToolRunner:
    def prove_ready(self, settings, *, lease: Optional[FolderLease] = None) -> ToolReadiness:
        return ToolReadiness(
            ready=False,
            lines=(UNAVAILABLE_TOOL_LINE,),
            problem=UNAVAILABLE_TOOL_PROBLEM,
        )

    def run(
        self,
        command: Sequence[str],
        *,
        lease: Optional[FolderLease] = None,
        deadline_seconds: Optional[float] = None,
        watch_progress: bool = False,
    ) -> ToolResult:
        raise ToolUnavailable(
            "Android media tool execution is not available yet."
        )


def default_tool_runner() -> ToolRunner:
    return UnavailableToolRunner()
