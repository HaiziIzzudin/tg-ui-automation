"""Optional native index repair on Android Termux.

The default is disabled: no bundled Windows program is ever selected, and a
Clip that might need a missing index is left unfinished without a permanent
verdict while local cut and sound rescue still run.  A person may configure an
absolute native executable; it must prove itself by rebuilding the shipped
non-confidential test pair in private scratch and passing the same read-back
check used by the Windows ladder.  A configured tool that fails to launch,
times out or disappears is a retryable machine fault.
"""

import os
import shutil
import tempfile
from dataclasses import dataclass
from typing import Callable, Optional, Tuple

from . import bounded_capture
from . import cleanup_engine
from . import clip_normalizer
from . import index_rebuild


@dataclass(frozen=True)
class RepairReadiness:
    ready: bool
    lines: Tuple[str, ...] = ()
    problem: str = ""
    rebuild_available: bool = False


DISABLED_LINE = (
    "Index rebuild: disabled; other supported repair steps are available."
)
READY_LINE = (
    "Index rebuild: ready. The configured native tool rebuilt a test Clip "
    "and passed read-back proof."
)
NOT_ABSOLUTE_LINE = (
    "Index rebuild: not ready. The configured program must be an absolute "
    "path to a native executable."
)
NOT_FOUND_LINE = (
    "Index rebuild: not ready. The program was not found at '{path}'."
)
NOT_NATIVE_LINE = (
    "Index rebuild: not ready. '{path}' is not a native executable for "
    "Termux."
)
CANNOT_REBUILD_LINE = (
    "Index rebuild: not ready. The configured program at '{path}' did not "
    "pass its test repair and read-back."
)
SCRATCH_LEFT_LINE = (
    "Index rebuild: not ready. Temporary proof files could not be removed "
    "at '{path}'."
)


class DisabledIndexRepair:
    """Default Android repair capability: no index rebuild is available."""

    readiness_line = DISABLED_LINE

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
    """Protocol-like base for a proved native index-repair extension."""

    readiness_line = ""

    def check_readiness(self) -> RepairReadiness:
        raise NotImplementedError

    def can_rebuild(self) -> bool:
        raise NotImplementedError


def _default_native_check(path: str) -> bool:
    """Return True only for an ELF executable, never a Windows binary."""
    if not path or path.casefold().endswith(".exe"):
        return False
    try:
        if not os.path.isfile(path):
            return False
        if os.name == "posix" and not os.access(path, os.X_OK):
            return False
        with open(path, "rb") as handle:
            magic = handle.read(4)
    except OSError:
        return False
    return magic.startswith(b"\x7fELF")


def _captured_outcome(tools, command, *, lease, deadline_seconds):
    """Run one command through an Android tool runner as a bounded outcome."""
    command = list(command)
    reducer = cleanup_engine.reducer_for_command(command)
    try:
        result = tools.run(
            command,
            lease=lease,
            deadline_seconds=deadline_seconds,
            watch_progress=False,
            reducer=reducer,
        )
    except TypeError as error:
        if "reducer" not in str(error):
            raise
        result = tools.run(
            command,
            lease=lease,
            deadline_seconds=deadline_seconds,
            watch_progress=False,
        )
    diagnostic = str(getattr(result, "output", "") or "")
    problem = str(getattr(result, "problem", "") or "")
    if problem:
        diagnostic = f"{problem}: {diagnostic}" if diagnostic else problem
    return bounded_capture.CapturedOutcome(
        return_code=int(getattr(result, "return_code", -1)),
        feed_complete=bool(getattr(result, "feed_complete", True)),
        diagnostic=diagnostic,
        diagnostic_truncated=bool(
            getattr(result, "diagnostic_truncated", False)
        ),
        read_error=str(getattr(result, "read_error", "") or ""),
        facts=getattr(result, "facts", None),
        stats=getattr(result, "stats", None),
    ), problem


class NativeIndexRepair:
    """A configured absolute native index-rebuild program that proved itself."""

    readiness_line = READY_LINE

    def __init__(
        self,
        tool_path: str,
        *,
        video_tool: str,
        tools,
        lease=None,
        deadline_seconds: float = 120.0,
        scratch_parent: Optional[str] = None,
        native_check: Optional[Callable[[str], bool]] = None,
        which: Optional[Callable] = None,
    ) -> None:
        self._tool_path = str(tool_path or "").strip()
        self._video_tool = video_tool
        self._tools = tools
        self._lease = lease
        self._deadline_seconds = float(deadline_seconds)
        self._scratch_parent = scratch_parent
        self._native_check = native_check or _default_native_check
        self._proven = False

    def can_rebuild(self) -> bool:
        return self._proven

    def _not_ready(self, line: str, problem: str) -> RepairReadiness:
        self._proven = False
        return RepairReadiness(
            ready=False,
            lines=(line,),
            problem=problem,
            rebuild_available=False,
        )

    def _path_problem(self):
        text = self._tool_path
        if not text or not os.path.isabs(text):
            return NOT_ABSOLUTE_LINE, (
                "the index repair program setting is not an absolute path; "
                "nothing was changed"
            )
        if not os.path.isfile(text):
            return NOT_FOUND_LINE.format(path=text), (
                f"the index repair program was not found at '{text}'; "
                "nothing was changed"
            )
        try:
            native = bool(self._native_check(text))
        except Exception:
            native = False
        if not native:
            return NOT_NATIVE_LINE.format(path=text), (
                f"'{text}' is not a native executable for Termux; "
                "nothing was changed"
            )
        return None

    def _outcome_runner(self, command):
        outcome, _problem = _captured_outcome(
            self._tools,
            command,
            lease=self._lease,
            deadline_seconds=self._deadline_seconds,
        )
        return outcome

    def check_readiness(self) -> RepairReadiness:
        self._proven = False
        path_problem = self._path_problem()
        if path_problem is not None:
            return self._not_ready(*path_problem)

        work = None
        cleanup_problem = ""
        try:
            work = tempfile.mkdtemp(
                prefix="tg-cleanup-repair-proof-",
                dir=self._scratch_parent,
            )
            check = index_rebuild.check_test_pair(
                self._tool_path,
                runner=self._outcome_runner,
                video_tool=self._video_tool,
                work_dir=work,
            )
        except Exception:
            check = index_rebuild.ToolCheck(
                ready=False,
                found=True,
                path=self._tool_path,
                sentence=CANNOT_REBUILD_LINE.format(path=self._tool_path),
            )
        finally:
            if work is not None:
                try:
                    shutil.rmtree(work)
                except OSError:
                    cleanup_problem = SCRATCH_LEFT_LINE.format(path=work)

        if cleanup_problem:
            return self._not_ready(
                cleanup_problem,
                "temporary repair proof files were left behind; nothing was changed",
            )
        if not check.ready:
            return self._not_ready(
                CANNOT_REBUILD_LINE.format(path=self._tool_path),
                "the configured index repair program failed its proof; "
                "nothing was changed",
            )
        self._proven = True
        return RepairReadiness(
            ready=True,
            lines=(READY_LINE,),
            problem="",
            rebuild_available=True,
        )

    def rebuild(
        self,
        reference_path: str,
        broken_path: str,
        output_path: str,
    ) -> index_rebuild.RebuildAttempt:
        """Run one bounded rebuild; launch/timeout faults are not failed rungs."""
        if not self._proven:
            return index_rebuild.RebuildAttempt(started=False, wrote=False)
        if self._path_problem() is not None:
            return index_rebuild.RebuildAttempt(started=False, wrote=False)
        command = index_rebuild.build_rebuild_command(
            self._tool_path, reference_path, broken_path, output_path
        )
        try:
            result = self._tools.run(
                command,
                lease=self._lease,
                deadline_seconds=self._deadline_seconds,
                watch_progress=False,
            )
        except OSError:
            return index_rebuild.RebuildAttempt(started=False, wrote=False)
        except Exception:
            return index_rebuild.RebuildAttempt(started=False, wrote=False)
        if str(getattr(result, "problem", "") or ""):
            # Launch failure, timeout or cancellation: a machine fault, never a
            # verdict about the Clip.
            return index_rebuild.RebuildAttempt(started=False, wrote=False)
        feed_complete = bool(getattr(result, "feed_complete", True))
        return index_rebuild.RebuildAttempt(
            started=True,
            wrote=feed_complete and clip_normalizer.has_content(output_path),
        )


def repair_for_settings(
    settings,
    *,
    tools,
    lease=None,
    video_tool: Optional[str] = None,
    scratch_parent: Optional[str] = None,
    deadline_seconds: float = 120.0,
    native_check: Optional[Callable[[str], bool]] = None,
):
    """Choose the Android repair capability from the private settings."""
    path = getattr(settings, "untrunc_path", None)
    if not path:
        return DisabledIndexRepair()
    return NativeIndexRepair(
        path,
        video_tool=video_tool or settings.ffmpeg_path,
        tools=tools,
        lease=lease,
        deadline_seconds=deadline_seconds,
        scratch_parent=scratch_parent,
        native_check=native_check,
    )
