"""Durable, per-machine state for the planned Windows reboot handoff.

The reboot handoff has to survive process restarts and be readable by every
supported Windows entry point on the machine. This module owns:

* the state folder (a private per-machine local application-data folder, with a
  test override through ``TGUI_HANDOFF_STATE_DIR``);
* one small JSON state document, written by atomic replacement and guarded by a
  cross-process file lock;
* a single-instance lock for the long-running Automator;
* safe-stop acknowledgment files written by owned/adopted helpers;
* positive process identities (process id plus creation time, never a bare id).

Nothing in this module ever issues a Windows restart, installs a task, or
touches a recording. Recording and cleanup faults never raise out of the small
public helpers used by the entry-point guards.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    import psutil
except Exception:  # pragma: no cover - psutil is a Windows dependency
    psutil = None

logger = logging.getLogger(__name__)

STATE_VERSION = 1

STATE_FILENAME = "handoff-state.json"
LOCK_FILENAME = "handoff.lock"
SINGLETON_FILENAME = "automator-instance.lock"
ACKS_FOLDER = "acks"
WORKERS_FOLDER = "workers"

PHASE_IDLE = "idle"
PHASE_PREPARING = "preparing"
PHASE_SUBMITTING = "submitting"
PHASE_ACCEPTED = "accepted"
PHASE_FAILED = "failed"
PHASE_CANCELED = "canceled"

VALID_PHASES = (
    PHASE_IDLE,
    PHASE_PREPARING,
    PHASE_SUBMITTING,
    PHASE_ACCEPTED,
    PHASE_FAILED,
    PHASE_CANCELED,
)

# Phases that mean a request may be in flight or work is being quiesced. New
# conflicting starts are refused while any of these is the current phase.
ACTIVE_PHASES = (PHASE_PREPARING, PHASE_SUBMITTING, PHASE_ACCEPTED)

# A request may still execute on the same boot in either of these phases.
REQUEST_POSSIBLE_PHASES = (PHASE_SUBMITTING, PHASE_ACCEPTED)

SUPPORTED_WRITERS = (
    "record_streams.py",
    "daily_cleanup.py",
    "move_old_recordings.py",
    "sort_legacy_participant_recordings.py",
)

LOCK_WAIT_SECONDS = 5.0
LOCK_POLL_SECONDS = 0.02

_SINGLETON_THREAD_LOCK = threading.Lock()
_SINGLETON_HELD = set()


class HandoffStateError(Exception):
    """Raised when the durable handoff document cannot be updated safely."""


class AttemptAlreadySpent(HandoffStateError):
    """Raised when this Windows boot already has a spent reboot attempt."""


class HandoffLockBusy(HandoffStateError):
    """Raised when another process holds the state lock for too long."""


@dataclass(frozen=True)
class ProcessIdentity:
    """One process proved by its process id and creation time."""

    pid: Optional[int]
    create_time: Optional[float] = None
    name: str = ""
    exe: str = ""
    cmdline: Tuple[str, ...] = field(default_factory=tuple)

    def describe(self) -> str:
        label = self.name or self.exe or "process"
        if self.pid is None:
            return f"{label} (unknown process id)"
        return f"{label} (pid {self.pid})"

    def as_dict(self) -> dict:
        return {
            "pid": self.pid,
            "create_time": self.create_time,
            "name": self.name,
            "exe": self.exe,
            "cmdline": list(self.cmdline),
        }


@dataclass(frozen=True)
class StateRead:
    """The answer to reading the durable handoff document."""

    ok: bool
    exists: bool
    state: Optional[dict] = None
    reason: str = ""


def state_directory() -> str:
    """Return the per-machine handoff state folder.

    ``TGUI_HANDOFF_STATE_DIR`` is a test/development override. Otherwise the
    current account's local application-data folder is used, beside the
    launcher's own startup diagnostic. A missing local-app-data value falls
    back to the system temporary folder so the Automator still has a durable
    place to keep its handoff state.
    """
    override = os.environ.get("TGUI_HANDOFF_STATE_DIR", "").strip()
    if override:
        return os.path.abspath(override)
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("PROGRAMDATA")
    if not base:
        base = tempfile.gettempdir()
    return os.path.join(os.path.abspath(base), "tg-ui-automation", "reboot-handoff")


def state_file_path(directory: Optional[str] = None) -> str:
    return os.path.join(directory or state_directory(), STATE_FILENAME)


def acks_directory(directory: Optional[str] = None) -> str:
    return os.path.join(directory or state_directory(), ACKS_FOLDER)


def _ensure_directory(path: str) -> None:
    if os.path.isdir(path):
        return
    if os.path.exists(path):
        raise OSError(f"'{path}' is not a folder")
    os.makedirs(path, exist_ok=True)


def atomic_write_json(path: str, payload: dict, *, durable: bool = True) -> None:
    """Write *payload* as JSON through a same-directory atomic replacement."""
    from . import atomic_json

    atomic_json.atomic_write_json(path, payload, durable=durable)


def _validate_state(payload: object) -> Tuple[Optional[dict], str]:
    if not isinstance(payload, dict):
        return None, "the handoff state is not a JSON object"
    version = payload.get("version")
    if isinstance(version, bool) or version != STATE_VERSION:
        return None, "the handoff state version is missing or unknown"
    phase = payload.get("phase")
    if phase not in VALID_PHASES:
        return None, "the handoff state phase is missing or unknown"
    boot_identity = payload.get("boot_identity")
    if boot_identity is not None and (
        not isinstance(boot_identity, str) or not boot_identity
    ):
        return None, "the handoff state boot identity is malformed"
    attempt_boot = payload.get("attempt_boot")
    if attempt_boot is not None and (
        not isinstance(attempt_boot, str) or not attempt_boot
    ):
        return None, "the handoff state attempt boot identity is malformed"
    if phase in ACTIVE_PHASES and not boot_identity:
        return None, "the active handoff state has no boot identity"
    for key in (
        "prepared_at",
        "submitted_at",
        "updated_at",
        "reason",
        "previous_boot",
    ):
        value = payload.get(key)
        if value is not None and not isinstance(value, str):
            return None, f"the handoff state field {key!r} is malformed"
    for list_key in ("forced_stops", "recovery"):
        value = payload.get(list_key)
        if value is None:
            continue
        if not isinstance(value, list):
            return None, f"the handoff state field {list_key!r} is malformed"
        for item in value:
            if not isinstance(item, dict):
                return (
                    None,
                    f"the handoff state field {list_key!r} holds a malformed entry",
                )
    epoch = payload.get("submitted_at_epoch")
    if epoch is not None and (
        isinstance(epoch, bool) or not isinstance(epoch, (int, float))
    ):
        return None, "the handoff state submission time is malformed"
    if phase in REQUEST_POSSIBLE_PHASES and epoch is None:
        return None, "the handoff state has no submission time"
    return payload, ""


class HandoffStateStore:
    """Read and atomically update the one per-machine handoff document."""

    def __init__(self, directory: Optional[str] = None):
        self.directory = os.path.abspath(directory or state_directory())
        self.path = os.path.join(self.directory, STATE_FILENAME)
        self.lock_path = os.path.join(self.directory, LOCK_FILENAME)

    # -- reads ---------------------------------------------------------

    def read(self) -> StateRead:
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except FileNotFoundError:
            return StateRead(True, False, None, "")
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return StateRead(
                False, True, None, f"the handoff state could not be read ({exc})"
            )
        state, problem = _validate_state(payload)
        if state is None:
            return StateRead(False, True, None, problem)
        return StateRead(True, True, state, "")

    def probe(self) -> Tuple[bool, str]:
        """Prove the state folder accepts a durable file update right now."""
        try:
            _ensure_directory(self.directory)
            probe_path = os.path.join(
                self.directory, f".probe-{uuid.uuid4().hex}.json"
            )
            atomic_write_json(probe_path, {"version": STATE_VERSION, "probe": True})
            try:
                os.unlink(probe_path)
            except OSError:
                pass
            return True, ""
        except Exception as exc:
            return False, f"the handoff state folder is not writable ({exc})"

    # -- locked updates ------------------------------------------------

    @contextmanager
    def _locked(self, timeout: float = LOCK_WAIT_SECONDS):
        _ensure_directory(self.directory)
        fd = os.open(
            self.lock_path,
            os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0),
            0o600,
        )
        acquired = False
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
                deadline = time.monotonic() + timeout
                while True:
                    try:
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        acquired = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise HandoffLockBusy(
                                "another process is updating the handoff state"
                            )
                        time.sleep(LOCK_POLL_SECONDS)
            else:  # pragma: no cover - Windows-only program
                import fcntl

                deadline = time.monotonic() + timeout
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        acquired = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise HandoffLockBusy(
                                "another process is updating the handoff state"
                            )
                        time.sleep(LOCK_POLL_SECONDS)
            yield
        finally:
            if acquired:
                try:
                    if os.name == "nt":
                        import msvcrt

                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:  # pragma: no cover
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass

    def update(self, mutate: Callable[[Optional[dict]], dict], timeout: float = LOCK_WAIT_SECONDS) -> dict:
        """Read, mutate and durably replace the state under one file lock.

        *mutate* receives the current valid state, or ``None`` when no state
        document exists. It must return the complete new state. A corrupt
        existing document is never overwritten: the caller has to reconcile it
        deliberately.
        """
        with self._locked(timeout):
            current_result = self.read()
            if not current_result.ok:
                raise HandoffStateError(current_result.reason)
            current = current_result.state
            new_payload = mutate(dict(current) if current is not None else None)
            valid, problem = _validate_state(new_payload)
            if valid is None:
                raise HandoffStateError(
                    f"refusing to write an invalid handoff state: {problem}"
                )
            try:
                atomic_write_json(self.path, valid)
            except OSError as exc:
                raise HandoffStateError(
                    f"the handoff state could not be written ({exc})"
                ) from exc
            return valid


def new_state(
    phase: str,
    *,
    boot_identity: Optional[str] = None,
    attempt_boot: Optional[str] = None,
    prepared_at: Optional[str] = None,
    submitted_at: Optional[str] = None,
    submitted_at_epoch: Optional[float] = None,
    updated_at: Optional[str] = None,
    reason: str = "",
    previous_boot: Optional[str] = None,
    forced_stops: Optional[Iterable[dict]] = None,
    recovery: Optional[Iterable[dict]] = None,
) -> dict:
    payload = {
        "version": STATE_VERSION,
        "phase": phase,
        "boot_identity": boot_identity,
        "attempt_boot": attempt_boot,
        "prepared_at": prepared_at,
        "submitted_at": submitted_at,
        "submitted_at_epoch": submitted_at_epoch,
        "updated_at": updated_at,
        "reason": reason,
        "previous_boot": previous_boot,
        "forced_stops": [dict(item) for item in (forced_stops or ())],
        "recovery": [dict(item) for item in (recovery or ())],
    }
    return payload


# ---------------------------------------------------------------------------
# Entry-point guards
# ---------------------------------------------------------------------------


def read_current_state(directory: Optional[str] = None) -> StateRead:
    return HandoffStateStore(directory).read()


def handoff_blocks_new_work(program: str = "") -> bool:
    """Return True while supported entry points must refuse new conflicting work.

    A corrupt or unreadable existing state document is conservative: a request
    may already be in flight, so new conflicting starts wait until durable
    state can be reconciled. A missing document blocks nothing.
    """
    try:
        result = read_current_state()
    except Exception:
        return True
    if not result.exists:
        return False
    if not result.ok:
        return True
    return result.state.get("phase") in ACTIVE_PHASES


def handoff_stop_requested(program: str = "") -> bool:
    """Return True when an owned helper should stop at its next safe point."""
    try:
        result = read_current_state()
    except Exception:
        return True
    if not result.exists or not result.ok:
        return result.exists
    return result.state.get("phase") in ACTIVE_PHASES


def handoff_requested() -> bool:
    return handoff_stop_requested()


# ---------------------------------------------------------------------------
# Safe-stop acknowledgments
# ---------------------------------------------------------------------------


def _ack_path(pid: int, directory: Optional[str] = None) -> str:
    return os.path.join(acks_directory(directory), f"ack-{int(pid)}.json")


def write_safe_stop_ack(
    program: str,
    identity: Optional[ProcessIdentity] = None,
    *,
    directory: Optional[str] = None,
    day_folder: str = "",
) -> bool:
    """Record that *program* reached a safe stopping point, then keep it durable.

    One small file per process under the state folder's acknowledgments
    directory. A missing or broken state folder is a quiet False: the helper
    still exits normally, and the Automator simply cannot rely on the ack.
    """
    try:
        if identity is None:
            identity = current_process_identity()
        if identity is None or identity.pid is None or int(identity.pid) <= 0:
            return False
        if (
            not isinstance(identity.create_time, (int, float))
            or isinstance(identity.create_time, bool)
            or float(identity.create_time) <= 0
        ):
            return False
        payload = {
            "version": STATE_VERSION,
            "program": program,
            "pid": identity.pid,
            "create_time": identity.create_time,
            "safe": True,
            "day_folder": str(day_folder or ""),
            "day_folder_physical": day_folder_physical_key(day_folder),
            "recorded_at": time.time(),
        }
        atomic_write_json(_ack_path(identity.pid, directory), payload)
        return True
    except Exception as exc:
        logger.debug(f"Could not record the safe-stop acknowledgment: {exc}")
        return False


def read_safe_stop_ack(
    pid: int,
    create_time: Optional[float],
    *,
    program: str = "",
    directory: Optional[str] = None,
    day_folder: str = "",
) -> bool:
    """Return True when a matching positive safe-stop acknowledgment exists."""
    try:
        path = _ack_path(pid, directory)
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError, json.JSONDecodeError):
        return False
    if not isinstance(payload, dict):
        return False
    if payload.get("version") != STATE_VERSION or payload.get("safe") is not True:
        return False
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if payload.get("pid") != pid:
        return False
    if program and payload.get("program") != program:
        return False
    stored = payload.get("create_time")
    if (
        not isinstance(stored, (int, float))
        or isinstance(stored, bool)
        or float(stored) <= 0
    ):
        return False
    if create_time is not None:
        if not isinstance(create_time, (int, float)) or isinstance(
            create_time, bool
        ):
            return False
        if abs(float(stored) - float(create_time)) > 0.05:
            return False
    if day_folder:
        stored_folder = str(payload.get("day_folder") or "")
        if not stored_folder:
            return False
        stored_key = payload.get(
            "day_folder_physical"
        ) or day_folder_physical_key(stored_folder)
        if str(stored_key) != day_folder_physical_key(day_folder):
            return False
    return True


# ---------------------------------------------------------------------------
# Owned worker recovery checkpoints and mutation guard
# ---------------------------------------------------------------------------


def _safe_program_name(program: str) -> str:
    return "".join(
        character if character.isalnum() or character in "-_" else "_"
        for character in str(program)
    ) or "worker"


def worker_folder(directory: Optional[str] = None) -> str:
    return os.path.join(
        os.path.abspath(directory or state_directory()), WORKERS_FOLDER
    )


def day_folder_physical_key(day_folder: Optional[str]) -> str:
    """Return the physical spelling of a Day Folder, for identity checks."""
    if not day_folder:
        return ""
    try:
        return os.path.normcase(os.path.realpath(os.path.abspath(str(day_folder))))
    except (OSError, ValueError):
        return os.path.normcase(os.path.abspath(str(day_folder)))


def _day_folder_stat_key(day_folder: Optional[str]) -> Optional[List[int]]:
    if not day_folder:
        return None
    try:
        info = os.stat(str(day_folder))
        return [int(info.st_dev), int(info.st_ino)]
    except (OSError, ValueError):
        return None


def _identity_suffix(identity: ProcessIdentity) -> str:
    # A live process id is unique on this machine; the exact creation time is
    # kept inside the marker and compared on every force-eligibility read, so a
    # tiny clock-conversion difference between two readers cannot hide a live
    # invocation's own checkpoint.
    if identity.pid is None:
        return ""
    return f"-{int(identity.pid)}"


def _worker_paths(
    program: str,
    directory: Optional[str] = None,
    identity: Optional[ProcessIdentity] = None,
) -> Tuple[str, str]:
    safe_program = _safe_program_name(program)
    folder = worker_folder(directory)
    suffix = _identity_suffix(identity) if identity is not None else ""
    return (
        os.path.join(folder, f"{safe_program}{suffix}.json"),
        os.path.join(folder, f"{safe_program}{suffix}.lock"),
    )


def _matching_worker_markers(
    program: str, directory: Optional[str] = None
) -> List[str]:
    folder = worker_folder(directory)
    safe_program = _safe_program_name(program)
    if not os.path.isdir(folder):
        return []
    matches = []
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    for name in names:
        if not name.endswith(".json"):
            continue
        stem = name[:-5]
        if stem == safe_program or stem.startswith(safe_program + "-"):
            matches.append(os.path.join(folder, name))
    return sorted(matches)


def _parse_worker_checkpoint(
    payload: object, program: str, where: str
) -> Tuple[Optional[dict], str]:
    if not isinstance(payload, dict):
        return None, "the worker checkpoint is not a JSON object"
    if payload.get("version") != STATE_VERSION:
        return None, "the worker checkpoint version is unknown"
    if payload.get("program") != str(program):
        return None, "the worker checkpoint belongs to another program"
    if not isinstance(payload.get("safe"), bool):
        return None, "the worker checkpoint does not say whether it is safe"
    return payload, ""


def record_worker_checkpoint(
    program: str,
    *,
    safe: bool,
    identity: Optional[ProcessIdentity] = None,
    phase: str = "",
    detail: str = "",
    day_folder: str = "",
    directory: Optional[str] = None,
) -> bool:
    """Durably record whether an owned worker is at a safe recovery boundary.

    The marker belongs to one positive process identity, so two Daily Cleanup
    runs inside different Day Folders never overwrite one another's status.
    """
    try:
        if identity is None:
            identity = current_process_identity()
        if identity is None or identity.pid is None:
            return False
        marker_path, _lock_path = _worker_paths(program, directory, identity)
        payload = {
            "version": STATE_VERSION,
            "program": str(program),
            "pid": identity.pid,
            "create_time": identity.create_time,
            "safe": bool(safe),
            "phase": str(phase),
            "detail": str(detail),
            "day_folder": str(day_folder or ""),
            "day_folder_physical": day_folder_physical_key(day_folder),
            "day_folder_stat": _day_folder_stat_key(day_folder),
            "updated_at": time.time(),
        }
        atomic_write_json(marker_path, payload)
        return True
    except Exception as exc:
        logger.debug(f"Could not record the worker checkpoint: {exc}")
        return False


def read_worker_checkpoint(
    program: str,
    *,
    directory: Optional[str] = None,
    identity: Optional[ProcessIdentity] = None,
    day_folder: Optional[str] = None,
) -> Tuple[Optional[dict], str]:
    """Read one worker's checkpoint, scoped by identity when known.

    Without an identity the one matching marker is returned for compatibility;
    when several invocations of the same program have markers, the caller must
    name the positive identity it is asking about.
    """
    if identity is not None and identity.pid is not None:
        marker_path, _lock_path = _worker_paths(program, directory, identity)
        try:
            with open(marker_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except FileNotFoundError:
            return None, "the worker checkpoint does not exist"
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return None, f"the worker checkpoint could not be read ({exc})"
        parsed, problem = _parse_worker_checkpoint(payload, program, marker_path)
        if parsed is None:
            return None, problem
        if day_folder and parsed.get("day_folder"):
            stored_key = parsed.get("day_folder_physical") or day_folder_physical_key(
                parsed.get("day_folder")
            )
            if stored_key != day_folder_physical_key(day_folder):
                return None, "the worker checkpoint names a different Day Folder"
        return parsed, ""
    paths = _matching_worker_markers(program, directory)
    if day_folder:
        wanted = day_folder_physical_key(day_folder)
        paths = [
            path
            for path in paths
            if _marker_day_folder_key(path, program) == wanted
        ]
    if not paths:
        return None, "the worker checkpoint does not exist"
    if len(paths) > 1:
        return (
            None,
            "more than one worker checkpoint matches this program; name "
            "the positive process identity",
        )
    marker_path = paths[0]
    try:
        with open(marker_path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except FileNotFoundError:
        return None, "the worker checkpoint does not exist"
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return None, f"the worker checkpoint could not be read ({exc})"
    return _parse_worker_checkpoint(payload, program, marker_path)


def _marker_day_folder_key(marker_path: str, program: str) -> str:
    try:
        with open(marker_path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError, json.JSONDecodeError):
        return ""
    if not isinstance(payload, dict):
        return ""
    stored = payload.get("day_folder_physical") or day_folder_physical_key(
        payload.get("day_folder")
    )
    return str(stored or "")


def _acquire_worker_lock(fd: int, *, timeout: float) -> bool:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
        os.lseek(fd, 0, os.SEEK_SET)
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(LOCK_POLL_SECONDS)
    else:  # pragma: no cover - Windows-only program
        import fcntl

        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except OSError:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(LOCK_POLL_SECONDS)


def _release_worker_lock(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:  # pragma: no cover
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


@contextmanager
def worker_mutation_guard(
    program: str,
    detail: str = "",
    *,
    identity: Optional[ProcessIdentity] = None,
    day_folder: str = "",
    directory: Optional[str] = None,
    lock_timeout: float = 10.0,
):
    """Mark a publication/disposal step unsafe while it is in flight.

    The worker holds an exclusive lock for the whole step. A forced stop asks
    for that same lock without waiting, so a worker in an unproved mutation is
    never killed; a worker at an ordinary boundary is not holding it.
    """
    if identity is None:
        identity = current_process_identity()
    marker_path, lock_path = _worker_paths(program, directory, identity)
    folder = os.path.dirname(marker_path)
    fd = None
    acquired = False
    try:
        _ensure_directory(folder)
        fd = os.open(
            lock_path,
            os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0),
            0o600,
        )
        acquired = _acquire_worker_lock(fd, timeout=lock_timeout)
        if not acquired:
            # A forced stop is inside the same guarded step. The worker must not
            # write and must not claim a safe boundary it has not reached.
            try:
                record_worker_checkpoint(
                    program,
                    safe=False,
                    identity=identity,
                    phase="guard_denied",
                    detail=detail,
                    day_folder=day_folder,
                    directory=directory,
                )
            except Exception:
                pass
            yield False
            return
        record_worker_checkpoint(
            program,
            safe=False,
            identity=identity,
            phase="mutation",
            detail=detail,
            day_folder=day_folder,
            directory=directory,
        )
        yield True
    finally:
        if acquired:
            try:
                record_worker_checkpoint(
                    program,
                    safe=True,
                    identity=identity,
                    phase="boundary",
                    detail="",
                    day_folder=day_folder,
                    directory=directory,
                )
            except Exception:
                pass
        if fd is not None:
            if acquired:
                _release_worker_lock(fd)
            try:
                os.close(fd)
            except OSError:
                pass


@contextmanager
def worker_force_eligibility(
    program: str,
    identity: Optional[ProcessIdentity],
    *,
    day_folder: Optional[str] = None,
    directory: Optional[str] = None,
):
    """Hold the worker's mutation lock and prove it is at a safe boundary.

    Yields ``(eligible, reason)``. When eligible, the caller keeps the lock
    until it finishes checking and terminating the worker, so the worker cannot
    enter a guarded publication or disposal step in between.
    """
    marker_path, lock_path = _worker_paths(program, directory, identity)
    if identity is None or identity.pid is None or identity.create_time is None:
        yield False, f"{program} has no positive process identity"
        return
    fd = None
    acquired = False
    try:
        if not os.path.isdir(os.path.dirname(marker_path)):
            yield False, f"{program} has not recorded a safe recovery boundary"
            return
        try:
            fd = os.open(
                lock_path,
                os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0),
                0o600,
            )
        except OSError as exc:
            yield False, f"{program}'s mutation guard could not be opened ({exc})"
            return
        acquired = _acquire_worker_lock(fd, timeout=0.0)
        if not acquired:
            yield (
                False,
                f"{program} is inside a publication or disposal step, so it "
                "cannot be force-closed",
            )
            return
        payload, problem = read_worker_checkpoint(
            program, directory=directory, identity=identity
        )
        if payload is None:
            others = _matching_worker_markers(program, directory)
            if any(os.path.abspath(path) != os.path.abspath(marker_path) for path in others):
                yield False, f"{program}'s checkpoint belongs to another process"
                return
            yield False, problem or f"{program}'s safe boundary is not proved"
            return
        if payload.get("pid") != identity.pid:
            yield False, f"{program}'s checkpoint belongs to another process"
            return
        stored_create = payload.get("create_time")
        if not isinstance(stored_create, (int, float)) or isinstance(
            stored_create, bool
        ):
            yield False, f"{program}'s checkpoint has no positive creation time"
            return
        if abs(float(stored_create) - float(identity.create_time)) > 0.05:
            yield False, f"{program}'s checkpoint belongs to another process"
            return
        if payload.get("safe") is not True:
            yield (
                False,
                f"{program} was not at a proved recoverable interruption boundary "
                f"({payload.get('phase') or 'unsafe step'})",
            )
            return
        stored_day = str(payload.get("day_folder") or "")
        if day_folder:
            if not stored_day:
                yield (
                    False,
                    f"{program}'s checkpoint names no Day Folder, so its "
                    "interruption boundary is not proved",
                )
                return
            stored_key = payload.get(
                "day_folder_physical"
            ) or day_folder_physical_key(stored_day)
            wanted_key = day_folder_physical_key(day_folder)
            if str(stored_key) != wanted_key:
                yield (
                    False,
                    f"{program}'s checkpoint names a different Day Folder, so its "
                    "interruption boundary is not proved",
                )
                return
            stored_stat = payload.get("day_folder_stat")
            wanted_stat = _day_folder_stat_key(day_folder)
            if stored_stat and wanted_stat and list(stored_stat) != wanted_stat:
                yield (
                    False,
                    f"{program}'s checkpoint names a different physical Day "
                    "Folder, so its interruption boundary is not proved",
                )
                return
        yield True, ""
    finally:
        if fd is not None:
            if acquired:
                _release_worker_lock(fd)
            try:
                os.close(fd)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Single-instance guard for the normal long-running Automator
# ---------------------------------------------------------------------------


class SingleInstanceGuard:
    """One machine-wide non-blocking lock held for the Automator's lifetime."""

    def __init__(self, path: str, fd: int):
        self.path = path
        self._fd = fd
        self._released = False

    @classmethod
    def acquire(cls, directory: Optional[str] = None) -> Optional["SingleInstanceGuard"]:
        folder = os.path.abspath(directory or state_directory())
        path = os.path.join(folder, SINGLETON_FILENAME)
        key = os.path.normcase(path)
        try:
            _ensure_directory(folder)
        except OSError as exc:
            logger.warning(
                "The single-instance lock folder is not available "
                f"({exc}); continuing without the duplicate guard."
            )
            return cls._unavailable(path)
        with _SINGLETON_THREAD_LOCK:
            if key in _SINGLETON_HELD:
                return None
            try:
                fd = os.open(
                    path,
                    os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0),
                    0o600,
                )
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    if os.fstat(fd).st_size == 0:
                        os.write(fd, b"\0")
                    os.lseek(fd, 0, os.SEEK_SET)
                    try:
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    except OSError:
                        os.close(fd)
                        return None
                else:  # pragma: no cover
                    import fcntl

                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError:
                        os.close(fd)
                        return None
            except OSError as exc:
                logger.warning(
                    "The single-instance lock could not be opened "
                    f"({exc}); continuing without the duplicate guard."
                )
                return cls._unavailable(path)
            _SINGLETON_HELD.add(key)
            return cls(path, fd)

    @classmethod
    def _unavailable(cls, path: str) -> "SingleInstanceGuard":
        return cls(path, -1)

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        if self._fd < 0:
            return
        key = os.path.normcase(self.path)
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(self._fd, 0, os.SEEK_SET)
                msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
            else:  # pragma: no cover
                import fcntl

                fcntl.flock(self._fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(self._fd)
        except OSError:
            pass
        self._fd = -1
        with _SINGLETON_THREAD_LOCK:
            _SINGLETON_HELD.discard(key)


# ---------------------------------------------------------------------------
# Positive process identity and supported-writer scanning
# ---------------------------------------------------------------------------


def _safe_process_info(proc) -> dict:
    info = getattr(proc, "info", None)
    if isinstance(info, dict) and info:
        return dict(info)
    result = {}
    for key in ("pid", "name", "cmdline", "create_time", "exe"):
        getter = getattr(proc, key, None)
        if callable(getter):
            try:
                result[key] = getter()
            except Exception:
                pass
        elif getter is not None:
            result[key] = getter
    return result


def identity_from_process(proc) -> ProcessIdentity:
    info = _safe_process_info(proc)
    pid = info.get("pid")
    if pid is None:
        pid = getattr(proc, "pid", None)
    create_time = info.get("create_time")
    if create_time is None and pid is not None and psutil is not None:
        try:
            create_time = psutil.Process(int(pid)).create_time()
        except Exception:
            create_time = None
    cmdline = info.get("cmdline") or ()
    if isinstance(cmdline, str):
        cmdline = (cmdline,)
    return ProcessIdentity(
        pid=int(pid) if pid is not None else None,
        create_time=float(create_time) if isinstance(create_time, (int, float)) else None,
        name=str(info.get("name") or ""),
        exe=str(info.get("exe") or ""),
        cmdline=tuple(str(item) for item in cmdline),
    )


def identity_for_handle(handle) -> ProcessIdentity:
    """Return a positive identity for a spawned child handle where possible."""
    if handle is None:
        return ProcessIdentity(None)
    pid = getattr(handle, "pid", None)
    create_time = getattr(handle, "create_time", None)
    cmdline = getattr(handle, "cmdline", ())
    name = getattr(handle, "name", "")
    exe = getattr(handle, "exe", "")
    if isinstance(cmdline, str):
        cmdline = (cmdline,)
    if pid is not None and psutil is not None and create_time is None:
        try:
            proc = psutil.Process(int(pid))
            create_time = proc.create_time()
            if not name:
                name = proc.name()
            if not exe:
                try:
                    exe = proc.exe()
                except Exception:
                    exe = ""
            if not cmdline:
                try:
                    cmdline = proc.cmdline()
                except Exception:
                    cmdline = ()
        except Exception:
            pass
    return ProcessIdentity(
        pid=int(pid) if pid is not None else None,
        create_time=float(create_time) if isinstance(create_time, (int, float)) else None,
        name=str(name or ""),
        exe=str(exe or ""),
        cmdline=tuple(str(item) for item in (cmdline or ())),
    )


def current_process_identity() -> Optional[ProcessIdentity]:
    try:
        if psutil is not None:
            return identity_from_process(psutil.Process(os.getpid()))
    except Exception:
        pass
    return ProcessIdentity(os.getpid())


def identity_is_gone(identity: Optional[ProcessIdentity]) -> Tuple[bool, str]:
    """Return whether the exact process identity is no longer alive.

    A different process that happens to reuse the old numeric process id is
    the old process being gone, not a surviving writer.
    """
    if identity is None:
        return False, "no process identity was recorded"
    if identity.pid is None:
        return True, ""
    if identity.create_time is None:
        return False, f"{identity.describe()} has no positive creation time"
    if psutil is None:
        return False, "the process table is not available"
    try:
        proc = psutil.Process(int(identity.pid))
        current_create_time = proc.create_time()
    except Exception as exc:
        name = type(exc).__name__
        if name in ("NoSuchProcess", "ZombieProcess"):
            return True, ""
        return False, f"{identity.describe()} could not be checked ({exc})"
    if abs(float(current_create_time) - float(identity.create_time)) > 0.05:
        return True, ""
    return False, f"{identity.describe()} is still running"


def descendant_identities(pid: Optional[int]) -> Tuple[Optional[List[ProcessIdentity]], str]:
    """Capture the live children of *pid* recursively, for exit verification."""
    if pid is None:
        return [], ""
    if psutil is None:
        return None, "the process table is not available"
    try:
        parent = psutil.Process(int(pid))
        children = parent.children(recursive=True)
    except Exception as exc:
        if type(exc).__name__ in ("NoSuchProcess", "ZombieProcess"):
            return [], ""
        return None, f"the children of pid {pid} could not be checked ({exc})"
    result = []
    for child in children:
        identity = identity_from_process(child)
        if identity.pid is not None:
            result.append(identity)
    return result, ""


def verify_identities_gone(identities: Iterable[ProcessIdentity]) -> Tuple[bool, str]:
    for identity in identities:
        gone, reason = identity_is_gone(identity)
        if not gone:
            return False, reason
    return True, ""


def identity_status(identity: Optional[ProcessIdentity]) -> Tuple[str, str]:
    """Classify an exact process identity as live, gone, or unknown.

    ``live`` means the named process id still exists with the same positive
    creation time. ``gone`` means it does not, including a different process
    that reused the old id. ``unknown`` means the answer could not be checked,
    which never authorises termination or counts as proof of exit.
    """
    if identity is None:
        return "unknown", "no process identity was recorded"
    if identity.pid is None:
        return "gone", ""
    if identity.create_time is None:
        return "unknown", f"{identity.describe()} has no positive creation time"
    if psutil is None:
        return "unknown", "the process table is not available"
    try:
        proc = psutil.Process(int(identity.pid))
        current_create_time = proc.create_time()
    except Exception as exc:
        name = type(exc).__name__
        if name in ("NoSuchProcess", "ZombieProcess"):
            return "gone", ""
        return "unknown", f"{identity.describe()} could not be checked ({exc})"
    try:
        difference = abs(
            float(current_create_time) - float(identity.create_time)
        )
    except (TypeError, ValueError):
        return "unknown", f"{identity.describe()} has no usable creation time"
    if difference > 0.05:
        return "gone", ""
    return "live", ""


def terminate_identity(
    identity: Optional[ProcessIdentity], *, force: bool = False
) -> Tuple[bool, str]:
    """Terminate exactly *identity*, never just a reused numeric process id.

    Returns ``(True, "")`` after the call was made to the matching process, or
    ``(True, "gone")`` when it was already gone. Returns ``(False, reason)``
    when ownership cannot be confirmed or the call failed.
    """
    status, reason = identity_status(identity)
    if status == "gone":
        return True, "gone"
    if status != "live":
        return False, reason
    assert identity is not None
    assert psutil is not None
    try:
        proc = psutil.Process(int(identity.pid))
        current_create_time = proc.create_time()
    except Exception as exc:
        name = type(exc).__name__
        if name in ("NoSuchProcess", "ZombieProcess"):
            return True, "gone"
        return False, f"{identity.describe()} could not be opened ({exc})"
    if abs(float(current_create_time) - float(identity.create_time)) > 0.05:
        return True, "gone"
    try:
        if force:
            proc.kill()
        else:
            proc.terminate()
    except Exception as exc:
        if type(exc).__name__ in ("NoSuchProcess", "ZombieProcess"):
            return True, "gone"
        return False, f"{identity.describe()} could not be terminated ({exc})"
    return True, ""


@dataclass(frozen=True)
class WriterScan:
    """The answer to looking for independent supported writers."""

    ok: bool
    independent: Tuple[Tuple[str, ProcessIdentity], ...] = ()
    reason: str = ""


def scan_supported_writers(
    owned_pids: Iterable[int] = (),
    supported_names: Sequence[str] = SUPPORTED_WRITERS,
) -> WriterScan:
    """Find supported helper/tool processes not owned by this Automator.

    Any cmdline read failure on a Python process is treated as an unaccounted
    supported writer: the handoff defers instead of guessing. A process table
    that cannot be read at all is also unaccounted.
    """
    if psutil is None:
        return WriterScan(False, (), "the process table is not available")
    owned = {int(pid) for pid in owned_pids if pid is not None}
    wanted = {name.lower() for name in supported_names}
    independent: List[Tuple[str, ProcessIdentity]] = []
    try:
        iterator = psutil.process_iter(
            ["pid", "name", "cmdline", "create_time", "exe"]
        )
        for proc in iterator:
            info = _safe_process_info(proc)
            pid = info.get("pid")
            if pid is None:
                pid = getattr(proc, "pid", None)
            if pid is None or int(pid) == os.getpid() or int(pid) in owned:
                continue
            cmdline = info.get("cmdline")
            if cmdline is None:
                try:
                    cmdline = proc.cmdline()
                except Exception as exc:
                    name = str(info.get("name") or "").lower()
                    if name in ("python.exe", "pythonw.exe", "python", "python3"):
                        return WriterScan(
                            False,
                            (),
                            f"a Python process (pid {pid}) could not be accounted for ({exc})",
                        )
                    continue
            if not cmdline:
                continue
            if isinstance(cmdline, str):
                cmdline = [cmdline]
            matched = ""
            for part in cmdline:
                base = os.path.basename(str(part)).lower()
                if base in wanted:
                    matched = base
                    break
            if matched:
                independent.append((matched, identity_from_process(proc)))
    except Exception as exc:
        return WriterScan(False, (), f"the process table could not be read ({exc})")
    return WriterScan(True, tuple(independent), "")
