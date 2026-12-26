"""Reusable stop boundary for one Daily Cleanup invocation.

A reboot handoff has three separate safety jobs that later concurrent cleanup
work (parallel groups, retries) must reuse unchanged:

* the mutation guard for protected publication/disposal/note writes;
* one invocation's own checkpoint and force-stop eligibility, keyed by its
  positive process identity and bound to its physical Day Folder;
* the owned tools' lifetime: new work is refused once stopping, live tools are
  stopped and proved gone, and only then may a safe-stop acknowledgment be
  written.

The boundary never writes an acknowledgment unless the caller has confirmed its
durable boundary and every owned tool is proved gone.  A denial or an uncertain
answer is reported as ``False`` with a plain reason, never silently upgraded to
success.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Optional, Tuple

from . import handoff
from .tool_supervisor import ToolSupervisor


class CleanupStopBoundary:
    """Own one run's stop bookkeeping, guarded writes and tool shutdown."""

    def __init__(
        self,
        program: str,
        day_folder: str,
        *,
        identity: Optional[handoff.ProcessIdentity] = None,
        directory: Optional[str] = None,
        supervisor: Optional[ToolSupervisor] = None,
    ) -> None:
        self.program = program
        self.day_folder = str(day_folder or "")
        self.identity = identity or handoff.current_process_identity()
        self.directory = directory
        self.supervisor = supervisor or ToolSupervisor()
        self._durable_boundary_safe = False
        self._acknowledged = False

    def new_work_blocked(self) -> bool:
        try:
            return bool(handoff.handoff_blocks_new_work(self.program))
        except Exception:
            return True

    def stop_requested(self) -> bool:
        try:
            return bool(handoff.handoff_stop_requested(self.program))
        except Exception:
            return True

    def record_safe_checkpoint(
        self, *, phase: str = "boundary", detail: str = ""
    ) -> bool:
        return handoff.record_worker_checkpoint(
            self.program,
            safe=True,
            identity=self.identity,
            phase=phase,
            detail=detail,
            day_folder=self.day_folder,
            directory=self.directory,
        )

    def record_unsafe_checkpoint(self, *, phase: str, detail: str = "") -> bool:
        return handoff.record_worker_checkpoint(
            self.program,
            safe=False,
            identity=self.identity,
            phase=phase,
            detail=detail,
            day_folder=self.day_folder,
            directory=self.directory,
        )

    @contextmanager
    def mutation_guard(self, detail: str):
        with handoff.worker_mutation_guard(
            self.program,
            detail,
            identity=self.identity,
            day_folder=self.day_folder,
            directory=self.directory,
        ) as permitted:
            yield permitted

    @contextmanager
    def protected_write(self, detail: str = "", *, write=None):
        """Run *write* only when the mutation guard was positively obtained."""
        with self.mutation_guard(detail) as permitted:
            if permitted is False:
                raise PermissionError(
                    "the cleanup's protected mutation guard was not obtained"
                )
            if write is None:
                yield
            else:
                yield write()

    def mark_durable_boundary(self, safe: bool = True) -> bool:
        self._durable_boundary_safe = bool(safe)
        if safe:
            return self.record_safe_checkpoint(detail="durable boundary reached")
        return self.record_unsafe_checkpoint(phase="uncertain", detail="")

    def shutdown_tools(self) -> Tuple[bool, str]:
        return self.supervisor.shutdown_and_confirm()

    def acknowledge_safe_stop(self) -> Tuple[bool, str]:
        """Write a safe-stop ack only when state and owned tools are proved."""
        if not self._durable_boundary_safe:
            return (
                False,
                "the cleanup's durable boundary was not confirmed, so no safe "
                "stop can be acknowledged",
            )
        tools_ok, tools_reason = self.shutdown_tools()
        if not tools_ok:
            return (
                False,
                f"owned tools could not be confirmed stopped ({tools_reason}), "
                "so no safe stop can be acknowledged",
            )
        if not self.record_safe_checkpoint(
            phase="boundary", detail="safe stop acknowledged"
        ):
            return (
                False,
                "the safe stop boundary could not be recorded durably, so no "
                "safe stop can be acknowledged",
            )
        written = handoff.write_safe_stop_ack(
            self.program,
            self.identity,
            directory=self.directory,
            day_folder=self.day_folder,
        )
        if not written:
            return False, "the safe-stop acknowledgment could not be written"
        self._acknowledged = True
        return True, ""

    @property
    def acknowledged(self) -> bool:
        return self._acknowledged
