"""Managed capacity profiles, evidence/policy validation and run ownership.

This module is the shared contract for the ultra-parallel capacity feature.
It owns:

* stable physical adapter and target keys;
* strict versioned evidence, policy and approval validation;
* canonical policy and review digests;
* atomic writes into ``cleanup-capacity`` inside this project folder;
* the per-profile write lock and the machine-wide nonblocking run token.

Nothing here inspects a Recording Day, touches a log file or probes hardware.
"""

from __future__ import annotations

import ctypes
import datetime as _dt
import hashlib
import json
import math
import os
import re
import sys
import threading
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import paths as project_paths

POLICY_SCHEMA_VERSION = 2
INTERNAL_POLICY_SCHEMA_VERSION = 1
EVIDENCE_SCHEMA_VERSION = 1
RECEIPT_SCHEMA_VERSION = 1
PROTOCOL_VERSION = 1

MAX_POLICY_BYTES = 64 * 1024
MAX_RECEIPT_BYTES = 64 * 1024
MAX_EVIDENCE_BYTES = 8 * 1024 * 1024

ALLOWED_ENCODERS = (
    "hevc_nvenc",
    "h264_nvenc",
    "hevc_amf",
    "h264_amf",
    "hevc_qsv",
    "h264_qsv",
)
BOX_NAMES = ("wide", "portrait", "square")
PROFILE_NAME_PATTERN = re.compile(r"[a-z][a-z0-9-]{0,31}")
REVIEW_ID_PATTERN = re.compile(r"[0-9a-f]{64}")
ADAPTER_KEY_PATTERN = re.compile(r"pci-[0-9a-f]{64}")
TARGET_KEY_PATTERN = re.compile(
    r"pci-[0-9a-f]{64}/(" + "|".join(ALLOWED_ENCODERS) + r")/("
    + "|".join(BOX_NAMES)
    + r")"
)
UTC_PATTERN = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z"
)
REVIEW_DOMAIN = "tgui-cleanup-capacity-review-v1"
RUN_TOKEN_NAME = "Global\\TelegramAutomator-CleanupCapacity-Run"
CAPACITY_ROOT_ENV = "CLEANUP_CAPACITY_ROOT"
MAX_CAPACITY_SLOTS = 128
MIN_COMMON_WINDOW_MS = 400
MIN_POSITIVE_INTERVALS = 1


class CapacityProfileError(Exception):
    """A malformed or unsafe managed capacity profile/request (exit 2)."""


class CapacityFormatError(CapacityProfileError):
    """A malformed managed file or schema value (exit 2)."""


class CapacityPathError(CapacityProfileError):
    """An unsafe or redirected profile path (exit 2)."""


class CapacityHoldError(Exception):
    """An operational hold that does not publish or grant capacity (exit 1)."""


class CapacityTokenBusy(CapacityHoldError):
    """Another new-mode run currently owns the machine-wide run token."""


class CapacityMissingError(CapacityHoldError):
    """A managed file that a valid pointer names is absent (exit 1 hold)."""


# ---------------------------------------------------------------------------
# Stable keys
# ---------------------------------------------------------------------------

def canonical_pnp_identity(identity: str) -> str:
    """Return the canonical Windows physical PnP instance identity."""
    return " ".join(str(identity).strip().split()).upper()


def adapter_key(identity: str) -> str:
    """Return the stable physical adapter key: pci- plus SHA-256 of identity."""
    canonical = canonical_pnp_identity(identity)
    return "pci-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def target_key(adapter: str, encoder_name: str, box_name: str) -> str:
    """Return one canonical target key."""
    return f"{adapter}/{encoder_name}/{box_name}"


def utc_text(moment: _dt.datetime) -> str:
    """Return one canonical UTC timestamp string for managed evidence."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=_dt.timezone.utc)
    return moment.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(text: str) -> _dt.datetime:
    """Parse one canonical UTC timestamp."""
    return _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))


def normalize_utc(moment: _dt.datetime) -> _dt.datetime:
    """Return *moment* as an aware UTC datetime."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=_dt.timezone.utc)
    return moment.astimezone(_dt.timezone.utc)


def split_target_key(key: str) -> Tuple[str, str, str]:
    """Split a canonical target key or raise CapacityFormatError."""
    if not isinstance(key, str) or not TARGET_KEY_PATTERN.fullmatch(key):
        raise CapacityFormatError(f"target key '{key}' is not canonical")
    adapter, encoder, box = key.split("/")
    return adapter, encoder, box


# ---------------------------------------------------------------------------
# Profile paths
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ProfilePaths:
    name: str
    root: str
    directory: str
    policy: str
    approval: str

    def evidence_path(self, measurement_id: str) -> str:
        return os.path.join(self.directory, f"evidence-{measurement_id}.json")

    def lock_path(self) -> str:
        return os.path.join(self.root, ".locks", f"{self.name}.lock")


def default_capacity_root() -> str:
    override = (os.environ.get(CAPACITY_ROOT_ENV) or "").strip()
    if override:
        return os.path.abspath(override)
    return os.path.join(project_paths.PROJECT_ROOT, "cleanup-capacity")


def _is_link_or_reparse(path: str) -> bool:
    try:
        if os.path.islink(path):
            return True
    except OSError:
        pass
    try:
        info = os.lstat(path)
    except OSError:
        return False
    attributes = getattr(info, "st_file_attributes", 0)
    if attributes & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
        return True
    try:
        if os.path.normcase(os.path.realpath(path)) != os.path.normcase(
            os.path.abspath(path)
        ):
            return True
    except OSError:
        return True
    return False


def _check_private_local_path(base: str, path: str) -> None:
    if path.startswith("\\\\") or path.startswith("//"):
        raise CapacityPathError(
            f"Capacity path '{path}' is a network/redirected path; choose a "
            "local profile location."
        )
    drive, _rest = os.path.splitdrive(os.path.abspath(path))
    if not drive:
        raise CapacityPathError(
            f"Capacity path '{path}' has no local drive letter."
        )
    base_abs = os.path.abspath(base)
    target_abs = os.path.abspath(path)
    try:
        common = os.path.commonpath(
            [os.path.normcase(base_abs), os.path.normcase(target_abs)]
        )
    except ValueError:
        common = ""
    if common != os.path.normcase(base_abs):
        raise CapacityPathError(
            f"Capacity path '{path}' escapes the local profile root '{base}'."
        )
    parts = target_abs[len(drive):].strip("\\/").split(os.sep)
    probe = drive + os.sep
    for part in parts:
        if not part:
            continue
        probe = os.path.join(probe, part)
        if os.path.lexists(probe) and _is_link_or_reparse(probe):
            raise CapacityPathError(
                f"Capacity path component '{probe}' is a link or redirected "
                "folder; refusing to write through it."
            )


def profile_paths(name: Optional[str] = None, *, root: Optional[str] = None) -> ProfilePaths:
    profile = name or "default"
    if not isinstance(profile, str) or not PROFILE_NAME_PATTERN.fullmatch(profile):
        raise CapacityPathError(
            f"Malformed capacity profile name '{profile}'; use lowercase "
            "letters, digits and hyphens, starting with a letter, at most "
            "32 characters."
        )
    base_root = root or default_capacity_root()
    base_root = os.path.abspath(base_root)
    _check_private_local_path(base_root, base_root)
    directory = os.path.join(base_root, profile)
    _check_private_local_path(base_root, directory)
    return ProfilePaths(
        name=profile,
        root=base_root,
        directory=directory,
        policy=os.path.join(directory, "policy.json"),
        approval=os.path.join(directory, "approval.json"),
    )


def ensure_profile_directory(paths: ProfilePaths) -> None:
    _check_private_local_path(paths.root, paths.directory)
    os.makedirs(paths.directory, exist_ok=True)
    if _is_link_or_reparse(paths.directory):
        raise CapacityPathError(
            f"Capacity profile folder '{paths.directory}' is redirected."
        )


# ---------------------------------------------------------------------------
# Cross-process locks and machine-wide run token
# ---------------------------------------------------------------------------

_LOCAL_LOCK_GUARD = threading.Lock()
_LOCAL_LOCKS: Dict[str, threading.Lock] = {}


def _local_lock_for(path: str) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(path))
    with _LOCAL_LOCK_GUARD:
        lock = _LOCAL_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOCAL_LOCKS[key] = lock
        return lock


class _FileExclusiveLock:
    """Nonblocking exclusive OS file lock plus an in-process guard."""

    def __init__(self, path: str, label: str) -> None:
        self.path = path
        self.label = label
        self._thread_lock = _local_lock_for(path)
        self._fd: Optional[int] = None
        self._held = False

    def acquire(self) -> None:
        if not self._thread_lock.acquire(blocking=False):
            raise CapacityTokenBusy(f"{self.label} is already held by another run")
        try:
            parent = os.path.dirname(os.path.abspath(self.path))
            os.makedirs(parent, exist_ok=True)
            fd = os.open(
                self.path,
                os.O_RDWR | os.O_CREAT,
                0o600,
            )
            try:
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"0")
                    os.lseek(fd, 0, os.SEEK_SET)
                if sys.platform == "win32":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except Exception:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise
            self._fd = fd
            self._held = True
        except CapacityTokenBusy:
            self._thread_lock.release()
            raise
        except Exception as error:
            self._thread_lock.release()
            raise CapacityTokenBusy(
                f"{self.label} cannot be acquired safely ({error})"
            )

    def release(self) -> None:
        if not self._held:
            return
        fd = self._fd
        self._fd = None
        self._held = False
        try:
            if fd is not None:
                if sys.platform == "win32":
                    try:
                        import msvcrt

                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    except Exception:
                        pass
                else:
                    try:
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except Exception:
                        pass
                try:
                    os.close(fd)
                except OSError:
                    pass
        finally:
            try:
                self._thread_lock.release()
            except RuntimeError:
                pass


class ProfileLock(_FileExclusiveLock):
    """Named per-profile exclusive lock for managed writes."""

    def __init__(self, paths: ProfilePaths) -> None:
        super().__init__(paths.lock_path(), f"Capacity profile lock '{paths.name}'")


class RunToken:
    """Machine-wide nonblocking exclusive token for benchmark/new-mode work.

    On Windows this is a named kernel mutex, released only by closing the
    handle (or process exit).  On other platforms a local lock file is used
    so the deterministic tests remain portable.
    """

    def __init__(self, root: Optional[str] = None) -> None:
        self._root = root
        self._handle: Optional[int] = None
        self._file_lock: Optional[_FileExclusiveLock] = None
        self._held = False

    def acquire(self) -> None:
        if self._held:
            raise CapacityTokenBusy("the machine-wide capacity run token is already held")
        if sys.platform == "win32":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.restype = ctypes.c_void_p
            kernel32.CreateMutexW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_wchar_p,
            ]
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            last_error = 0
            handle = None
            for name in (
                RUN_TOKEN_NAME,
                RUN_TOKEN_NAME.replace("Global\\", "Local\\", 1),
            ):
                ctypes.set_last_error(0)
                handle = kernel32.CreateMutexW(None, 1, name)
                last_error = ctypes.get_last_error()
                if handle:
                    break
                if last_error != 5:  # ERROR_ACCESS_DENIED on Global namespace
                    break
            if not handle:
                raise CapacityHoldError(
                    "The machine-wide capacity run token could not be created "
                    f"(Windows error {last_error}); no benchmark or cleanup ran."
                )
            if last_error == 183:  # ERROR_ALREADY_EXISTS
                kernel32.CloseHandle(handle)
                raise CapacityTokenBusy(
                    "Another ultra-parallel run or capacity benchmark is already "
                    "using this computer."
                )
            self._handle = int(handle)
            self._held = True
            return
        base = self._root or default_capacity_root()
        lock_path = os.path.join(base, ".locks", "run-token.lock")
        lock = _FileExclusiveLock(lock_path, "the machine-wide capacity run token")
        lock.acquire()
        self._file_lock = lock
        self._held = True

    def release(self) -> None:
        if not self._held:
            return
        self._held = False
        if self._handle is not None:
            try:
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
                kernel32.CloseHandle(ctypes.c_void_p(self._handle))
            except Exception:
                pass
            self._handle = None
        if self._file_lock is not None:
            self._file_lock.release()
            self._file_lock = None

    def __enter__(self) -> "RunToken":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


# ---------------------------------------------------------------------------
# Atomic bytes and strict JSON
# ---------------------------------------------------------------------------

def atomic_write_bytes(path: str, data: bytes) -> None:
    """Write *data* atomically as a private same-directory replacement."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    temporary = os.path.join(
        directory,
        f".tmp-{os.getpid()}-{uuid.uuid4().hex}.json",
    )
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(temporary, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.lexists(temporary):
            try:
                os.unlink(temporary)
            except OSError:
                pass


def canonical_json_bytes(payload: Any) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _reject_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise CapacityFormatError(f"duplicate JSON key '{key}'")
        result[key] = value
    return result


def _reject_constant(value):
    raise CapacityFormatError(f"nonfinite JSON number '{value}' is not allowed")


def parse_strict_json(
    raw: bytes,
    *,
    max_bytes: int,
    what: str,
    allow_float: bool = False,
) -> Any:
    if not isinstance(raw, (bytes, bytearray)):
        raise CapacityFormatError(f"{what} was not bytes")
    if len(raw) > max_bytes:
        raise CapacityFormatError(
            f"{what} is larger than the {max_bytes}-byte limit"
        )
    try:
        text = bytes(raw).decode("utf-8")
    except UnicodeDecodeError:
        raise CapacityFormatError(f"{what} is not valid UTF-8") from None

    def parse_float(text_value: str):
        if not allow_float:
            raise CapacityFormatError(f"{what} must not contain floating-point numbers")
        value = float(text_value)
        if not math.isfinite(value):
            raise CapacityFormatError(f"{what} contains a nonfinite number")
        return value

    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicates,
            parse_constant=_reject_constant,
            parse_float=parse_float,
        )
    except CapacityFormatError:
        raise
    except (ValueError, TypeError) as error:
        raise CapacityFormatError(f"{what} is not valid JSON: {error}") from None


def read_managed_json(
    path: str,
    *,
    max_bytes: int,
    what: str,
    allow_float: bool = False,
) -> Tuple[Any, bytes, str]:
    try:
        with open(path, "rb") as handle:
            raw = handle.read(max_bytes + 1)
    except FileNotFoundError:
        raise FileNotFoundError(path) from None
    except OSError as error:
        raise CapacityFormatError(f"{what} could not be read: {error}") from None
    data = parse_strict_json(
        raw, max_bytes=max_bytes, what=what, allow_float=allow_float
    )
    return data, raw, hashlib.sha256(raw).hexdigest()


def _require_object(value: Any, what: str) -> dict:
    if not isinstance(value, dict):
        raise CapacityFormatError(f"{what} must be a JSON object")
    return value


def _require_exact_keys(value: Any, keys: Sequence[str], what: str) -> dict:
    obj = _require_object(value, what)
    expected = set(keys)
    actual = set(obj)
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    if missing:
        raise CapacityFormatError(
            f"{what} is missing required field(s): {', '.join(missing)}"
        )
    if extra:
        raise CapacityFormatError(
            f"{what} has unknown field(s): {', '.join(extra)}"
        )
    return obj


def _require_int(
    value: Any,
    what: str,
    minimum: Optional[int] = None,
    maximum: Optional[int] = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CapacityFormatError(f"{what} must be an integer")
    if minimum is not None and value < minimum:
        raise CapacityFormatError(f"{what} must be at least {minimum}")
    if maximum is not None and value > maximum:
        raise CapacityFormatError(f"{what} must be at most {maximum}")
    return value


def _require_str(value: Any, what: str, *, nonempty: bool = False) -> str:
    if not isinstance(value, str):
        raise CapacityFormatError(f"{what} must be a string")
    if nonempty and not value.strip():
        raise CapacityFormatError(f"{what} must not be empty")
    return value


def _require_hex_digest(value: Any, what: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or not REVIEW_ID_PATTERN.fullmatch(value)
    ):
        raise CapacityFormatError(
            f"{what} must be 64 lowercase hexadecimal characters"
        )
    return value


def _require_uuid(value: Any, what: str) -> str:
    if not isinstance(value, str):
        raise CapacityFormatError(f"{what} must be a canonical UUID string")
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        raise CapacityFormatError(f"{what} must be a canonical UUID") from None
    if str(parsed) != value:
        raise CapacityFormatError(f"{what} must be a canonical lowercase UUID")
    return value


def _require_utc(value: Any, what: str) -> str:
    if not isinstance(value, str) or not UTC_PATTERN.fullmatch(value):
        raise CapacityFormatError(f"{what} must be an RFC 3339 UTC timestamp ending in Z")
    try:
        _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise CapacityFormatError(f"{what} is not a valid UTC timestamp") from None
    return value


def _require_target_map(
    value: Any,
    what: str,
    *,
    minimum: int = 0,
    maximum: int = MAX_CAPACITY_SLOTS,
    require_nonempty: bool = False,
) -> Dict[str, int]:
    obj = _require_object(value, what)
    result: Dict[str, int] = {}
    if require_nonempty and not obj:
        raise CapacityFormatError(f"{what} must not be empty")
    for key, count in obj.items():
        if not isinstance(key, str) or not TARGET_KEY_PATTERN.fullmatch(key):
            raise CapacityFormatError(f"{what} has a noncanonical target key '{key}'")
        result[key] = _require_int(count, f"{what}.{key}", minimum, maximum)
    return result


def _require_adapter_map(value: Any, what: str) -> Dict[str, int]:
    obj = _require_object(value, what)
    result: Dict[str, int] = {}
    for key, count in obj.items():
        if not isinstance(key, str) or not ADAPTER_KEY_PATTERN.fullmatch(key):
            raise CapacityFormatError(f"{what} has a noncanonical adapter key '{key}'")
        result[key] = _require_int(count, f"{what}.{key}", 0, MAX_CAPACITY_SLOTS)
    return result


# ---------------------------------------------------------------------------
# Policy
# ---------------------------------------------------------------------------

def _current_box_shapes() -> Dict[str, Any]:
    from . import clip_normalizer

    return {
        "wide": clip_normalizer.LANDSCAPE,
        "portrait": clip_normalizer.PORTRAIT,
        "square": clip_normalizer.SQUARE,
    }


def box_dimensions_text(box_name: str) -> str:
    """Return the current output picture size for *box_name* as WIDTHxHEIGHT."""
    shape = _current_box_shapes().get(box_name)
    if shape is None:
        raise CapacityFormatError(f"unknown Day Box '{box_name}'")
    return f"{shape.width}x{shape.height}"


def box_name_for_picture(text: str) -> Optional[str]:
    """Map an output WIDTHxHEIGHT string to its current Day Box name."""
    if not isinstance(text, str):
        return None
    wanted = text.strip().lower()
    for box_name, shape in _current_box_shapes().items():
        if wanted == f"{shape.width}x{shape.height}".lower():
            return box_name
    return None


def normalize_policy(policy: dict) -> dict:
    """Return the canonical internal policy shape with zero rows removed."""
    requested = policy["requested"]
    return {
        "schema_version": INTERNAL_POLICY_SCHEMA_VERSION,
        "measurement_id": policy["measurement_id"],
        "evidence_digest": policy["evidence_digest"],
        "requested": {
            "total_slots": int(requested["total_slots"]),
            "adapter_slots": {
                key: int(value)
                for key, value in sorted(requested.get("adapter_slots", {}).items())
                if int(value) != 0
            },
            "target_slots": {
                key: int(value)
                for key, value in sorted(requested.get("target_slots", {}).items())
                if int(value) != 0
            },
        },
    }


def canonical_policy_bytes(policy: dict) -> bytes:
    return canonical_json_bytes(normalize_policy(policy))


def canonical_policy_digest(policy: dict) -> str:
    return hashlib.sha256(canonical_policy_bytes(policy)).hexdigest()


def compute_review_id(profile: str, evidence_digest: str, policy_digest: str) -> str:
    payload = canonical_json_bytes(
        {
            "domain": REVIEW_DOMAIN,
            "profile": profile,
            "evidence_digest": evidence_digest,
            "policy_digest": policy_digest,
        }
    )
    return hashlib.sha256(payload).hexdigest()


def _adapter_display_names(
    evidence: dict, supplied: Optional[Dict[str, str]] = None
) -> Dict[str, str]:
    names: Dict[str, str] = {}
    adapters = (evidence.get("environment") or {}).get("adapters", {})
    for key, entry in adapters.items():
        name = entry.get("display_name") if isinstance(entry, dict) else ""
        if isinstance(name, str) and name.strip():
            names[key] = name.strip()
    for key, name in (supplied or {}).items():
        if isinstance(name, str) and name.strip():
            names[key] = name.strip()
    return names


def policy_file_bytes(
    policy: dict,
    evidence: dict,
    evidence_digest: str,
    *,
    adapter_names: Optional[Dict[str, str]] = None,
) -> bytes:
    """Render the human-readable editable policy file (schema v2)."""
    internal = normalize_policy(policy)
    names = _adapter_display_names(evidence, adapter_names)
    rows = []
    for key, slots in sorted(internal["requested"]["target_slots"].items()):
        adapter, encoder, box = split_target_key(key)
        rows.append(
            {
                "adapter": names.get(adapter, adapter),
                "adapter_id": adapter,
                "encoder": encoder,
                "picture": box_dimensions_text(box),
                "slots": int(slots),
            }
        )
    external = {
        "schema_version": POLICY_SCHEMA_VERSION,
        "measurement_id": internal["measurement_id"],
        "evidence_digest": evidence_digest,
        "requested": {"limits": rows},
    }
    return (json.dumps(external, ensure_ascii=False, indent=2) + "\n").encode(
        "utf-8"
    )


def _validate_policy_v1(
    obj: dict,
    evidence: dict,
    evidence_digest: str,
    what: str,
) -> dict:
    requested = _require_exact_keys(
        obj["requested"],
        ("total_slots", "adapter_slots", "target_slots"),
        f"{what}.requested",
    )
    total = _require_int(
        requested["total_slots"],
        f"{what}.requested.total_slots",
        0,
        MAX_CAPACITY_SLOTS,
    )
    adapters = _require_adapter_map(
        requested["adapter_slots"], f"{what}.requested.adapter_slots"
    )
    targets = _require_target_map(
        requested["target_slots"], f"{what}.requested.target_slots"
    )
    known_targets = set(evidence.get("targets", {}))
    known_adapters = set(evidence.get("environment", {}).get("adapters", {}))
    for key in adapters:
        if key not in known_adapters:
            raise CapacityFormatError(
                f"{what}.requested.adapter_slots.{key} does not occur in the "
                "current evidence"
            )
    for key in targets:
        if key not in known_targets:
            raise CapacityFormatError(
                f"{what}.requested.target_slots.{key} does not occur in the "
                "current evidence"
            )
        if key.split("/", 1)[0] not in known_adapters:
            raise CapacityFormatError(
                f"{what}.requested.target_slots.{key} has no matching adapter "
                "in the current evidence"
            )

    target_sum_by_adapter: Dict[str, int] = {}
    for key, cap in targets.items():
        adapter = key.split("/", 1)[0]
        target_sum_by_adapter[adapter] = target_sum_by_adapter.get(adapter, 0) + cap
        if cap > 0:
            adapter_cap = adapters.get(adapter, 0)
            if adapter_cap <= 0:
                raise CapacityFormatError(
                    f"{what}.requested.target_slots.{key} is positive but "
                    f"adapter_slots.{adapter} is zero"
                )
            if cap > adapter_cap:
                raise CapacityFormatError(
                    f"{what}.requested.target_slots.{key} ({cap}) is above "
                    f"adapter_slots.{adapter} ({adapter_cap})"
                )
            if cap > total:
                raise CapacityFormatError(
                    f"{what}.requested.target_slots.{key} ({cap}) is above "
                    f"total_slots ({total})"
                )
    for adapter, cap in adapters.items():
        if cap > 0:
            on_adapter = target_sum_by_adapter.get(adapter, 0)
            if on_adapter <= 0:
                raise CapacityFormatError(
                    f"{what}.requested.adapter_slots.{adapter} is positive but "
                    "no positive target slot is requested on that adapter"
                )
            if cap > on_adapter:
                raise CapacityFormatError(
                    f"{what}.requested.adapter_slots.{adapter} ({cap}) is above "
                    f"the sum of its target slots ({on_adapter})"
                )
            if cap > total:
                raise CapacityFormatError(
                    f"{what}.requested.adapter_slots.{adapter} ({cap}) is above "
                    f"total_slots ({total})"
                )
    adapter_sum = sum(adapters.values())
    if total > adapter_sum:
        raise CapacityFormatError(
            f"{what}.requested.total_slots ({total}) is above the sum of "
            f"adapter_slots ({adapter_sum})"
        )
    return normalize_policy(obj)


def _validate_policy_v2(
    obj: dict,
    evidence: dict,
    evidence_digest: str,
    what: str,
) -> dict:
    requested = _require_exact_keys(obj["requested"], ("limits",), f"{what}.requested")
    limits = requested["limits"]
    if not isinstance(limits, list):
        raise CapacityFormatError(f"{what}.requested.limits must be an array of limit rows")
    known_targets = set(evidence.get("targets", {}))
    known_adapters = set(evidence.get("environment", {}).get("adapters", {}))
    targets: Dict[str, int] = {}
    for index, row in enumerate(limits):
        row_what = f"{what}.requested.limits[{index}]"
        item = _require_exact_keys(
            row,
            ("adapter", "adapter_id", "encoder", "picture", "slots"),
            row_what,
        )
        _require_str(item["adapter"], f"{row_what}.adapter", nonempty=True)
        adapter = _require_str(
            item["adapter_id"], f"{row_what}.adapter_id", nonempty=True
        )
        if not ADAPTER_KEY_PATTERN.fullmatch(adapter):
            raise CapacityFormatError(
                f"{row_what}.adapter_id has a noncanonical adapter key '{adapter}'"
            )
        encoder = _require_str(
            item["encoder"], f"{row_what}.encoder", nonempty=True
        )
        if encoder not in ALLOWED_ENCODERS:
            raise CapacityFormatError(
                f"{row_what}.encoder '{encoder}' is not a hardware encoder"
            )
        picture = _require_str(
            item["picture"], f"{row_what}.picture", nonempty=True
        )
        box = box_name_for_picture(picture)
        if box is None:
            raise CapacityFormatError(
                f"{row_what}.picture '{picture}' is not a current output size "
                f"({', '.join(box_dimensions_text(name) for name in BOX_NAMES)})"
            )
        slots = _require_int(item["slots"], f"{row_what}.slots", 0, MAX_CAPACITY_SLOTS)
        key = target_key(adapter, encoder, box)
        if key in targets:
            raise CapacityFormatError(f"{what} lists the same target {key} more than once")
        if key not in known_targets:
            raise CapacityFormatError(
                f"{what} row {index} target {key} does not occur in the current evidence"
            )
        if adapter not in known_adapters:
            raise CapacityFormatError(
                f"{what} row {index} adapter {adapter} does not occur in the current evidence"
            )
        targets[key] = slots
    total = sum(targets.values())
    if total > MAX_CAPACITY_SLOTS:
        raise CapacityFormatError(
            f"{what}.requested.limits asks for {total} slots, above the maximum "
            f"{MAX_CAPACITY_SLOTS}"
        )
    adapter_slots: Dict[str, int] = {}
    for key, slots in targets.items():
        adapter = key.split("/", 1)[0]
        adapter_slots[adapter] = adapter_slots.get(adapter, 0) + int(slots)
    internal = {
        "schema_version": INTERNAL_POLICY_SCHEMA_VERSION,
        "measurement_id": obj["measurement_id"],
        "evidence_digest": evidence_digest,
        "requested": {
            "total_slots": total,
            "adapter_slots": adapter_slots,
            "target_slots": targets,
        },
    }
    return normalize_policy(internal)


def validate_policy(
    data: Any,
    evidence: dict,
    evidence_digest: str,
    *,
    what: str = "capacity policy",
) -> dict:
    """Validate policy syntax/caps against *evidence* and return normalized."""
    obj = _require_exact_keys(
        data,
        ("schema_version", "measurement_id", "evidence_digest", "requested"),
        what,
    )
    version = _require_int(obj["schema_version"], f"{what}.schema_version", 1, 2)
    _require_uuid(obj["measurement_id"], f"{what}.measurement_id")
    if _require_hex_digest(obj["evidence_digest"], f"{what}.evidence_digest") != evidence_digest:
        raise CapacityFormatError(
            f"{what}.evidence_digest does not match the saved evidence file"
        )
    if obj["measurement_id"] != evidence.get("measurement_id"):
        raise CapacityFormatError(
            f"{what}.measurement_id does not match the saved evidence"
        )
    if version == 1:
        return _validate_policy_v1(obj, evidence, evidence_digest, what)
    return _validate_policy_v2(obj, evidence, evidence_digest, what)


def policy_grant_problems(policy: dict, evidence: dict) -> List[str]:
    """Return why *policy* is not a valid positive, jointly proved grant."""
    problems: List[str] = []
    requested = policy.get("requested", {})
    targets = {
        key: int(value)
        for key, value in requested.get("target_slots", {}).items()
        if int(value) > 0
    }
    if not targets:
        return [
            "the requested limits are all zero; that is a valid hold, not an "
            "approvable processing grant"
        ]
    passed_vectors = []
    for trial in evidence.get("trials", []):
        if trial.get("verdict") == "passed":
            passed_vectors.append(
                {
                    key: int(value)
                    for key, value in trial.get("vector", {}).items()
                    if int(value) > 0
                }
            )
    jointly_covered = False
    for vector in passed_vectors:
        if all(vector.get(target, 0) >= count for target, count in targets.items()):
            jointly_covered = True
            break
    if not jointly_covered:
        problems.append(
            "the requested target counts are not jointly covered by any single "
            "passed trial vector; edit the request to a proved vector or measure "
            "a new trial"
        )
    for domain in evidence.get("environment", {}).get("shared_domains", []):
        ceiling = domain.get("ceiling")
        if ceiling is None:
            continue
        domain_targets = set(domain.get("target_keys", []))
        requested_in_domain = sum(
            count for key, count in targets.items() if key in domain_targets
        )
        if requested_in_domain > int(ceiling):
            problems.append(
                f"the request asks for {requested_in_domain} slots in shared "
                f"domain '{domain.get('name')}', above its known ceiling {ceiling}"
            )
    return problems


# ---------------------------------------------------------------------------
# Evidence
# ---------------------------------------------------------------------------

_TRIAL_VERDICTS = (
    "passed",
    "failed",
    "busy",
    "timed_out",
    "aborted",
    "not_tested",
)
_PHASES = ("baseline", "joint")
_PLAN_NAMES = ("default-focus-pair-mixed", "explicit-cumulative")
_LANES = ("baseline", "pair", "mixed", "explicit")
_WORKER_OUTCOMES = (
    "completed",
    "failed",
    "busy",
    "timed_out",
    "aborted",
    "start_error",
)


def _validate_environment(environment: Any) -> dict:
    env = _require_exact_keys(
        environment,
        (
            "host_id",
            "windows_build",
            "tool",
            "binding_revision",
            "production_recipe_revision",
            "adapters",
            "shared_domains",
        ),
        "evidence.environment",
    )
    _require_str(env["host_id"], "evidence.environment.host_id", nonempty=True)
    _require_str(env["windows_build"], "evidence.environment.windows_build", nonempty=True)
    tool = _require_exact_keys(
        env["tool"], ("path", "version", "digest"), "evidence.environment.tool"
    )
    _require_str(tool["path"], "evidence.environment.tool.path", nonempty=True)
    _require_str(tool["version"], "evidence.environment.tool.version", nonempty=True)
    _require_hex_digest(tool["digest"], "evidence.environment.tool.digest")
    _require_str(env["binding_revision"], "evidence.environment.binding_revision", nonempty=True)
    _require_str(
        env["production_recipe_revision"],
        "evidence.environment.production_recipe_revision",
        nonempty=True,
    )
    adapters = _require_object(env["adapters"], "evidence.environment.adapters")
    for key, item in adapters.items():
        if not isinstance(key, str) or not ADAPTER_KEY_PATTERN.fullmatch(key):
            raise CapacityFormatError(
                f"evidence.environment.adapters has a noncanonical key '{key}'"
            )
        if not isinstance(item, dict):
            raise CapacityFormatError(
                f"evidence.environment.adapters.{key} must be an object"
            )
        required_adapter_keys = {
            "pnp_id",
            "vendor_id",
            "device_id",
            "driver_id",
            "driver_version",
            "luid",
            "dxgi_selector",
            "cuda_selector",
        }
        allowed_adapter_keys = required_adapter_keys | {"display_name"}
        missing = sorted(required_adapter_keys - set(item))
        extra = sorted(set(item) - allowed_adapter_keys)
        if missing or extra:
            raise CapacityFormatError(
                f"evidence.environment.adapters.{key} keys mismatch; "
                f"missing={missing}, extra={extra}"
            )
        entry = item
        if "display_name" in entry:
            _require_str(
                entry["display_name"],
                f"evidence.environment.adapters.{key}.display_name",
                nonempty=True,
            )
        pnp_id = _require_str(
            entry["pnp_id"], f"evidence.environment.adapters.{key}.pnp_id", nonempty=True
        )
        if adapter_key(pnp_id) != key:
            raise CapacityFormatError(
                f"evidence.environment.adapters.{key} does not match its pnp_id"
            )
        _require_int(entry["vendor_id"], f"evidence.environment.adapters.{key}.vendor_id", 0)
        _require_int(entry["device_id"], f"evidence.environment.adapters.{key}.device_id", 0)
        _require_str(entry["driver_id"], f"evidence.environment.adapters.{key}.driver_id")
        _require_str(
            entry["driver_version"],
            f"evidence.environment.adapters.{key}.driver_version",
        )
        luid = entry["luid"]
        if (
            not isinstance(luid, list)
            or len(luid) != 2
            or any(isinstance(v, bool) or not isinstance(v, int) for v in luid)
        ):
            raise CapacityFormatError(
                f"evidence.environment.adapters.{key}.luid must be two integers"
            )
        for selector_name in ("dxgi_selector", "cuda_selector"):
            selector = entry[selector_name]
            if selector is not None and (
                isinstance(selector, bool) or not isinstance(selector, int)
            ):
                raise CapacityFormatError(
                    f"evidence.environment.adapters.{key}.{selector_name} "
                    "must be an integer or null"
                )
    domains = env["shared_domains"]
    if not isinstance(domains, list):
        raise CapacityFormatError("evidence.environment.shared_domains must be an array")
    for index, item in enumerate(domains):
        domain = _require_exact_keys(
            item,
            ("name", "target_keys", "ceiling", "source", "source_version"),
            f"evidence.environment.shared_domains[{index}]",
        )
        _require_str(domain["name"], f"shared_domains[{index}].name", nonempty=True)
        keys = domain["target_keys"]
        if not isinstance(keys, list) or any(
            not isinstance(key, str) or not TARGET_KEY_PATTERN.fullmatch(key)
            for key in keys
        ):
            raise CapacityFormatError(
                f"shared_domains[{index}].target_keys must be target keys"
            )
        ceiling = domain["ceiling"]
        if ceiling is not None:
            _require_int(ceiling, f"shared_domains[{index}].ceiling", 0)
        _require_str(domain["source"], f"shared_domains[{index}].source", nonempty=True)
        _require_str(
            domain["source_version"],
            f"shared_domains[{index}].source_version",
            nonempty=True,
        )
    return env


def _validate_fixture(fixture: Any) -> dict:
    obj = _require_exact_keys(
        fixture,
        (
            "generator_id",
            "generator_version",
            "seed",
            "variants",
        ),
        "evidence.fixture",
    )
    _require_str(obj["generator_id"], "evidence.fixture.generator_id", nonempty=True)
    if isinstance(obj["generator_version"], bool) or not isinstance(
        obj["generator_version"], (int, str)
    ):
        raise CapacityFormatError(
            "evidence.fixture.generator_version must be a string or integer"
        )
    _require_int(obj["seed"], "evidence.fixture.seed", 0)
    variants = obj["variants"]
    if not isinstance(variants, list) or not variants:
        raise CapacityFormatError("evidence.fixture.variants must be a nonempty array")
    names = set()
    for index, item in enumerate(variants):
        variant = _require_exact_keys(
            item,
            (
                "name",
                "width",
                "height",
                "picture_count",
                "picture_rate",
                "sound_sample_rate",
                "sound_channels",
                "expected_samples",
                "content_digest",
            ),
            f"evidence.fixture.variants[{index}]",
        )
        name = _require_str(
            variant["name"], f"fixture.variants[{index}].name", nonempty=True
        )
        if name in names:
            raise CapacityFormatError(f"fixture variant '{name}' was repeated")
        names.add(name)
        width = _require_int(variant["width"], f"fixture.variants[{index}].width", 2, 4096)
        height = _require_int(variant["height"], f"fixture.variants[{index}].height", 2, 4096)
        if width % 2 or height % 2:
            raise CapacityFormatError("fixture picture size must be even")
        pictures = _require_int(
            variant["picture_count"], f"fixture.variants[{index}].picture_count", 1, 6000
        )
        rate = _require_int(
            variant["picture_rate"], f"fixture.variants[{index}].picture_rate", 1, 120
        )
        sample_rate = _require_int(
            variant["sound_sample_rate"],
            f"fixture.variants[{index}].sound_sample_rate",
            1,
            192000,
        )
        channels = _require_int(
            variant["sound_channels"], f"fixture.variants[{index}].sound_channels", 1, 8
        )
        expected = _require_int(
            variant["expected_samples"],
            f"fixture.variants[{index}].expected_samples",
            1,
        )
        if pictures % rate == 0 and expected != sample_rate * (pictures // rate):
            raise CapacityFormatError(
                f"fixture.variants[{index}].expected_samples does not match its "
                "duration and sample rate"
            )
        _require_hex_digest(
            variant["content_digest"], f"fixture.variants[{index}].content_digest"
        )
    return obj


def _validate_worker(worker: Any, what: str) -> dict:
    obj = _require_exact_keys(
        worker,
        (
            "target_key",
            "pid",
            "selector",
            "binding_passed",
            "diagnostic",
            "progress_samples",
            "window_pictures",
            "decoded_pictures",
            "sound_proof_passed",
            "decode_passed",
            "finish_ms",
            "outcome",
        ),
        what,
    )
    key = obj["target_key"]
    if not isinstance(key, str) or not TARGET_KEY_PATTERN.fullmatch(key):
        raise CapacityFormatError(f"{what}.target_key is not canonical")
    if obj["pid"] is not None:
        _require_int(obj["pid"], f"{what}.pid", 0)
    _require_str(obj["selector"], f"{what}.selector", nonempty=True)
    if not isinstance(obj["binding_passed"], bool):
        raise CapacityFormatError(f"{what}.binding_passed must be a boolean")
    if not isinstance(obj["diagnostic"], str):
        raise CapacityFormatError(f"{what}.diagnostic must be a string")
    if len(obj["diagnostic"].encode("utf-8", "replace")) > 64 * 1024:
        raise CapacityFormatError(f"{what}.diagnostic is above the 64 KiB bound")
    samples = obj["progress_samples"]
    if not isinstance(samples, list):
        raise CapacityFormatError(f"{what}.progress_samples must be an array")
    previous_ms = -1
    for index, sample in enumerate(samples):
        if (
            not isinstance(sample, list)
            or len(sample) != 2
            or any(isinstance(v, bool) or not isinstance(v, int) for v in sample)
        ):
            raise CapacityFormatError(
                f"{what}.progress_samples[{index}] must be [milliseconds, frames]"
            )
        if sample[0] < previous_ms or sample[0] < 0 or sample[1] < 0:
            raise CapacityFormatError(
                f"{what}.progress_samples must be sorted nonnegative pairs"
            )
        previous_ms = sample[0]
    for name in (
        "window_pictures",
        "decoded_pictures",
        "finish_ms",
    ):
        value = obj[name]
        if value is not None:
            _require_int(value, f"{what}.{name}", 0)
    for name in ("sound_proof_passed", "decode_passed"):
        value = obj[name]
        if value is not None and not isinstance(value, bool):
            raise CapacityFormatError(f"{what}.{name} must be a boolean or null")
    if obj["outcome"] not in _WORKER_OUTCOMES:
        raise CapacityFormatError(f"{what}.outcome is unknown")
    return obj


def _validate_repeat(repeat: Any, what: str) -> dict:
    obj = _require_exact_keys(
        repeat,
        (
            "window_start_ms",
            "window_ms",
            "workers",
            "host_observations",
            "encoder_telemetry",
        ),
        what,
    )
    for name in ("window_start_ms", "window_ms"):
        value = obj[name]
        if value is not None:
            _require_int(value, f"{what}.{name}", 0)
    workers = obj["workers"]
    if not isinstance(workers, list):
        raise CapacityFormatError(f"{what}.workers must be an array")
    for index, worker in enumerate(workers):
        _validate_worker(worker, f"{what}.workers[{index}]")
    if obj["host_observations"] is not None and not isinstance(
        obj["host_observations"], dict
    ):
        raise CapacityFormatError(f"{what}.host_observations must be an object or null")
    if obj["encoder_telemetry"] is not None and not isinstance(
        obj["encoder_telemetry"], dict
    ):
        raise CapacityFormatError(f"{what}.encoder_telemetry must be an object or null")
    return obj


def _passed_worker_overlap_ok(workers: Sequence[dict]) -> bool:
    if not workers:
        return False
    common_start = 0
    common_end: Optional[int] = None
    for worker in workers:
        samples = worker["progress_samples"]
        advancing = [sample[0] for sample in samples if sample[1] > 0]
        if len(samples) < 2 or not advancing:
            return False
        common_start = max(common_start, min(advancing))
        last_ms = samples[-1][0]
        common_end = last_ms if common_end is None else min(common_end, last_ms)
        positive = 0
        for previous, current in zip(samples, samples[1:]):
            if previous[1] >= 0 and current[1] > previous[1]:
                positive += 1
        if positive < MIN_POSITIVE_INTERVALS:
            return False
    if common_end is None or common_end - common_start < MIN_COMMON_WINDOW_MS:
        return False
    return True


def _validate_evidence_structure(evidence: Any) -> dict:
    obj = _require_exact_keys(
        evidence,
        (
            "schema_version",
            "measurement_id",
            "started_utc",
            "completed_utc",
            "protocol_version",
            "environment",
            "fixture",
            "targets",
            "trial_ceiling",
            "plan_strategy",
            "trials",
            "recommendation",
        ),
        "evidence",
    )
    _require_int(obj["schema_version"], "evidence.schema_version", 1, 1)
    _require_uuid(obj["measurement_id"], "evidence.measurement_id")
    started = _require_utc(obj["started_utc"], "evidence.started_utc")
    completed = _require_utc(obj["completed_utc"], "evidence.completed_utc")
    start_dt = _dt.datetime.fromisoformat(started.replace("Z", "+00:00"))
    end_dt = _dt.datetime.fromisoformat(completed.replace("Z", "+00:00"))
    if end_dt < start_dt:
        raise CapacityFormatError("evidence.completed_utc is before started_utc")
    _require_int(obj["protocol_version"], "evidence.protocol_version", 1, 1)
    environment = _validate_environment(obj["environment"])
    _validate_fixture(obj["fixture"])

    targets_obj = _require_object(obj["targets"], "evidence.targets")
    targets: Dict[str, dict] = {}
    for key, item in targets_obj.items():
        adapter, encoder, box = split_target_key(key)
        entry = _require_exact_keys(
            item,
            (
                "adapter_key",
                "backend",
                "encoder",
                "box",
                "recipe_digest",
                "selector",
                "readiness",
                "reason",
            ),
            f"evidence.targets.{key}",
        )
        if entry["adapter_key"] != adapter:
            raise CapacityFormatError(
                f"evidence.targets.{key}.adapter_key does not match the target key"
            )
        if entry["encoder"] != encoder:
            raise CapacityFormatError(
                f"evidence.targets.{key}.encoder does not match the target key"
            )
        if entry["box"] != box:
            raise CapacityFormatError(
                f"evidence.targets.{key}.box does not match the target key"
            )
        _require_str(entry["backend"], f"evidence.targets.{key}.backend", nonempty=True)
        expected_backend = {
            "nvenc": "NVENC",
            "amf": "AMF",
            "qsv": "QSV",
        }.get(encoder.split("_", 1)[1])
        if entry["backend"] != expected_backend:
            raise CapacityFormatError(
                f"evidence.targets.{key}.backend '{entry['backend']}' does not "
                f"match encoder '{encoder}'"
            )
        if adapter in environment["adapters"]:
            expected_vendor = {"NVENC": 0x10DE, "AMF": 0x1002, "QSV": 0x8086}.get(
                entry["backend"]
            )
            actual_vendor = environment["adapters"][adapter].get("vendor_id")
            if expected_vendor is not None and actual_vendor != expected_vendor:
                raise CapacityFormatError(
                    f"evidence.targets.{key} names backend '{entry['backend']}' "
                    "on an adapter from another vendor"
                )
        _require_hex_digest(
            entry["recipe_digest"], f"evidence.targets.{key}.recipe_digest"
        )
        _require_str(entry["selector"], f"evidence.targets.{key}.selector", nonempty=True)
        _require_str(entry["readiness"], f"evidence.targets.{key}.readiness", nonempty=True)
        _require_str(entry["reason"], f"evidence.targets.{key}.reason")
        if adapter not in environment["adapters"]:
            raise CapacityFormatError(
                f"evidence.targets.{key} names adapter '{adapter}' missing from "
                "evidence.environment.adapters"
            )
        targets[key] = entry

    if not targets:
        raise CapacityFormatError("evidence.targets must not be empty")
    ceiling = _require_target_map(
        obj["trial_ceiling"],
        "evidence.trial_ceiling",
        minimum=1,
        maximum=MAX_CAPACITY_SLOTS,
        require_nonempty=True,
    )
    if sum(ceiling.values()) > MAX_CAPACITY_SLOTS:
        raise CapacityFormatError(
            f"evidence.trial_ceiling total exceeds {MAX_CAPACITY_SLOTS} children"
        )
    for key, count in ceiling.items():
        if key not in targets:
            raise CapacityFormatError(
                f"evidence.trial_ceiling.{key} is missing from evidence.targets"
            )

    strategy = _require_exact_keys(
        obj["plan_strategy"], ("name", "rows"), "evidence.plan_strategy"
    )
    if strategy["name"] not in _PLAN_NAMES:
        raise CapacityFormatError("evidence.plan_strategy.name is unknown")
    rows = strategy["rows"]
    if not isinstance(rows, list) or not rows:
        raise CapacityFormatError("evidence.plan_strategy.rows must be a nonempty array")
    for index, item in enumerate(rows):
        row = _require_exact_keys(
            item, ("phase", "vector", "lane"), f"evidence.plan_strategy.rows[{index}]"
        )
        if row["phase"] not in _PHASES:
            raise CapacityFormatError(f"plan row {index} has an unknown phase")
        if row["lane"] not in _LANES:
            raise CapacityFormatError(f"plan row {index} has an unknown lane")
        vector = _require_target_map(
            row["vector"],
            f"evidence.plan_strategy.rows[{index}].vector",
            minimum=1,
            maximum=MAX_CAPACITY_SLOTS,
            require_nonempty=True,
        )
        if sum(vector.values()) > MAX_CAPACITY_SLOTS:
            raise CapacityFormatError(
                f"plan row {index} exceeds {MAX_CAPACITY_SLOTS} children"
            )
        for key, count in vector.items():
            if key not in targets:
                raise CapacityFormatError(f"plan row {index} names unknown target '{key}'")
            if count > ceiling.get(key, 0):
                raise CapacityFormatError(
                    f"plan row {index} exceeds the recorded trial ceiling for '{key}'"
                )

    trials = obj["trials"]
    if not isinstance(trials, list) or not trials:
        raise CapacityFormatError("evidence.trials must be a nonempty array")
    if len(trials) != len(rows):
        raise CapacityFormatError(
            "evidence.trials must match the plan rows one-for-one"
        )
    baseline_passed: set = set()
    passed_vectors: List[Dict[str, int]] = []
    trial_objects: List[dict] = []
    for index, item in enumerate(trials):
        trial = _require_exact_keys(
            item,
            ("vector", "phase", "verdict", "reason", "repeats"),
            f"evidence.trials[{index}]",
        )
        vector = _require_target_map(
            trial["vector"],
            f"evidence.trials[{index}].vector",
            minimum=1,
            maximum=MAX_CAPACITY_SLOTS,
            require_nonempty=True,
        )
        if sum(vector.values()) > MAX_CAPACITY_SLOTS:
            raise CapacityFormatError(
                f"evidence.trials[{index}] exceeds {MAX_CAPACITY_SLOTS} children"
            )
        for key, count in vector.items():
            if key not in targets:
                raise CapacityFormatError(
                    f"evidence.trials[{index}] names unknown target '{key}'"
                )
            if count > ceiling.get(key, 0):
                raise CapacityFormatError(
                    f"evidence.trials[{index}] exceeds trial_ceiling for '{key}'"
                )
        if trial["phase"] not in _PHASES:
            raise CapacityFormatError(f"evidence.trials[{index}].phase is unknown")
        if trial["verdict"] not in _TRIAL_VERDICTS:
            raise CapacityFormatError(f"evidence.trials[{index}].verdict is unknown")
        _require_str(trial["reason"], f"evidence.trials[{index}].reason")
        row = rows[index]
        if row["phase"] != trial["phase"] or row["vector"] != vector:
            raise CapacityFormatError(
                f"evidence.trials[{index}] does not match its plan row"
            )
        if trial["phase"] == "baseline":
            if len(vector) != 1 or next(iter(vector.values())) != 1:
                raise CapacityFormatError(
                    "a baseline trial must be a single target with count 1"
                )
        repeats = trial["repeats"]
        if not isinstance(repeats, list) or len(repeats) > 2:
            raise CapacityFormatError(
                f"evidence.trials[{index}].repeats must hold zero to two records"
            )
        for repeat_index, repeat in enumerate(repeats):
            _validate_repeat(
                repeat, f"evidence.trials[{index}].repeats[{repeat_index}]"
            )
        if trial["verdict"] == "passed":
            if len(repeats) != 2:
                raise CapacityFormatError(
                    f"evidence.trials[{index}] passed without two complete repeats"
                )
            expected_counts = vector
            for repeat_index, repeat in enumerate(repeats):
                start = repeat["window_start_ms"]
                span = repeat["window_ms"]
                if start is None or span is None or span < MIN_COMMON_WINDOW_MS:
                    raise CapacityFormatError(
                        f"evidence.trials[{index}].repeats[{repeat_index}] "
                        "lacks a qualified common progress window"
                    )
                counts: Dict[str, int] = {}
                workers = repeat["workers"]
                for worker in workers:
                    counts[worker["target_key"]] = (
                        counts.get(worker["target_key"], 0) + 1
                    )
                    if (
                        worker["binding_passed"] is not True
                        or worker["decode_passed"] is not True
                        or worker["sound_proof_passed"] is not True
                        or worker["outcome"] != "completed"
                        or worker["decoded_pictures"] is None
                        or worker["decoded_pictures"] <= 0
                        or worker["window_pictures"] is None
                        or worker["window_pictures"] <= 0
                        or worker["finish_ms"] is None
                        or worker["finish_ms"] <= 0
                    ):
                        raise CapacityFormatError(
                            f"evidence.trials[{index}].repeats[{repeat_index}] "
                            "contains an unproved worker"
                        )
                if counts != expected_counts:
                    raise CapacityFormatError(
                        f"evidence.trials[{index}].repeats[{repeat_index}] "
                        "does not name exactly the counted workers"
                    )
                if not _passed_worker_overlap_ok(workers):
                    raise CapacityFormatError(
                        f"evidence.trials[{index}].repeats[{repeat_index}] "
                        "lacks the required sustained overlapping progress"
                    )
            if trial["phase"] == "baseline":
                baseline_passed.add(next(iter(vector)))
            passed_vectors.append(vector)
        trial_objects.append(trial)

    for index, trial in enumerate(trial_objects):
        if trial["verdict"] != "passed" or trial["phase"] != "joint":
            continue
        for key in trial["vector"]:
            if key not in baseline_passed:
                raise CapacityFormatError(
                    f"evidence.trials[{index}] passed a joint vector without a "
                    f"passed baseline for '{key}'"
                )

    recommendation = _require_exact_keys(
        obj["recommendation"], ("vector", "normalized_score", "reason"),
        "evidence.recommendation",
    )
    rec_vector = _require_target_map(
        recommendation["vector"],
        "evidence.recommendation.vector",
        minimum=1,
        maximum=MAX_CAPACITY_SLOTS,
    )
    if sum(rec_vector.values()) > MAX_CAPACITY_SLOTS:
        raise CapacityFormatError(
            f"evidence.recommendation.vector exceeds {MAX_CAPACITY_SLOTS} slots"
        )
    for key in rec_vector:
        if key not in targets:
            raise CapacityFormatError("evidence.recommendation names an unknown target")
    score = recommendation["normalized_score"]
    if score is not None:
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            raise CapacityFormatError(
                "evidence.recommendation.normalized_score must be a number or null"
            )
        if not math.isfinite(float(score)):
            raise CapacityFormatError(
                "evidence.recommendation.normalized_score must be finite"
            )
    _require_str(recommendation["reason"], "evidence.recommendation.reason")
    if rec_vector:
        if score is None:
            raise CapacityFormatError(
                "a positive recommendation must carry a normalized_score"
            )
        if rec_vector not in passed_vectors:
            raise CapacityFormatError(
                "evidence.recommendation must match one passed trial vector"
            )
    else:
        if score is not None:
            raise CapacityFormatError(
                "an empty recommendation must have a null normalized_score"
            )
        if passed_vectors:
            raise CapacityFormatError(
                "passed trial rows exist but the recommendation is empty"
            )
    return obj


def validate_evidence_bytes(raw: bytes) -> Tuple[dict, str]:
    evidence = parse_strict_json(
        raw, max_bytes=MAX_EVIDENCE_BYTES, what="capacity evidence", allow_float=True
    )
    _validate_evidence_structure(evidence)
    return evidence, hashlib.sha256(raw).hexdigest()


# ---------------------------------------------------------------------------
# Receipt
# ---------------------------------------------------------------------------

def validate_receipt_shape(
    data: Any,
    *,
    what: str = "capacity approval receipt",
) -> dict:
    """Validate receipt syntax/schema only, without comparing it to a request."""
    obj = _require_exact_keys(
        data,
        (
            "schema_version",
            "profile",
            "approved_utc",
            "measurement_id",
            "evidence_digest",
            "policy_digest",
            "review_id",
        ),
        what,
    )
    _require_int(obj["schema_version"], f"{what}.schema_version", 1, 1)
    _require_str(obj["profile"], f"{what}.profile", nonempty=True)
    _require_utc(obj["approved_utc"], f"{what}.approved_utc")
    _require_uuid(obj["measurement_id"], f"{what}.measurement_id")
    _require_hex_digest(obj["evidence_digest"], f"{what}.evidence_digest")
    _require_hex_digest(obj["policy_digest"], f"{what}.policy_digest")
    _require_hex_digest(obj["review_id"], f"{what}.review_id")
    return obj


def receipt_mismatch_problems(
    receipt: dict,
    *,
    profile: str,
    evidence: dict,
    evidence_digest: str,
    policy: dict,
    what: str = "capacity approval receipt",
) -> List[str]:
    """Return why a syntactically valid receipt does not approve *policy*."""
    problems: List[str] = []
    if receipt["profile"] != profile:
        problems.append(
            f"{what}.profile '{receipt['profile']}' does not match profile '{profile}'"
        )
    if receipt["measurement_id"] != policy.get("measurement_id") or receipt[
        "measurement_id"
    ] != evidence.get("measurement_id"):
        problems.append(
            f"{what}.measurement_id does not match the current policy and evidence"
        )
    if receipt["evidence_digest"] != evidence_digest:
        problems.append(
            f"{what}.evidence_digest does not match the saved evidence bytes"
        )
    policy_digest = canonical_policy_digest(policy)
    if receipt["policy_digest"] != policy_digest:
        problems.append(
            f"{what}.policy_digest does not match the current validated policy"
        )
    expected_review = compute_review_id(profile, evidence_digest, policy_digest)
    if receipt["review_id"] != expected_review:
        problems.append(
            f"{what}.review_id does not match this exact reviewed request"
        )
    return problems


def validate_receipt(
    data: Any,
    *,
    profile: str,
    evidence: dict,
    evidence_digest: str,
    policy: dict,
    what: str = "capacity approval receipt",
) -> dict:
    obj = validate_receipt_shape(data, what=what)
    problems = receipt_mismatch_problems(
        obj,
        profile=profile,
        evidence=evidence,
        evidence_digest=evidence_digest,
        policy=policy,
        what=what,
    )
    if problems:
        raise CapacityFormatError(problems[0])
    return obj


# ---------------------------------------------------------------------------
# Loaded profile snapshots for measurement (and the later review/approve)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LoadedPolicy:
    raw: dict
    normalized: dict
    digest: str
    evidence: dict
    evidence_digest: str
    evidence_path: str


def load_validated_policy(paths: ProfilePaths) -> Optional[LoadedPolicy]:
    """Return the current coherent policy/evidence pair, or None when absent.

    A policy that exists without coherent evidence, or any malformed managed
    file, raises CapacityFormatError.  Orphan evidence files are never used.
    """
    if not os.path.exists(paths.policy):
        return None
    policy_raw, _policy_bytes, _policy_file_digest = read_managed_json(
        paths.policy,
        max_bytes=MAX_POLICY_BYTES,
        what="capacity policy",
        allow_float=False,
    )
    try:
        measurement_id = policy_raw["measurement_id"]
        evidence_digest = policy_raw["evidence_digest"]
    except (TypeError, KeyError):
        raise CapacityFormatError(
            "capacity policy is missing measurement_id or evidence_digest"
        )
    _require_uuid(measurement_id, "capacity policy.measurement_id")
    _require_hex_digest(evidence_digest, "capacity policy.evidence_digest")
    evidence_path = paths.evidence_path(measurement_id)
    try:
        with open(evidence_path, "rb") as handle:
            raw = handle.read(MAX_EVIDENCE_BYTES + 1)
    except FileNotFoundError:
        raise CapacityMissingError(
            f"capacity policy points to missing evidence file '{measurement_id}'"
        ) from None
    except OSError as error:
        raise CapacityFormatError(
            f"capacity evidence could not be read: {error}"
        ) from None
    evidence, actual_digest = validate_evidence_bytes(raw)
    if actual_digest != evidence_digest:
        raise CapacityFormatError(
            "capacity policy.evidence_digest does not match the saved evidence bytes"
        )
    normalized = validate_policy(
        policy_raw, evidence, actual_digest, what="capacity policy"
    )
    return LoadedPolicy(
        raw=normalized,
        normalized=normalized,
        digest=canonical_policy_digest(normalized),
        evidence=evidence,
        evidence_digest=actual_digest,
        evidence_path=evidence_path,
    )


def validate_evidence(evidence: Any) -> dict:
    """Validate an in-memory evidence document and return it."""
    _validate_evidence_structure(evidence)
    return evidence
