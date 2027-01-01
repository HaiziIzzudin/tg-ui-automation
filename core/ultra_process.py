"""Reviewed-capacity ultra-parallel processing for one Day Folder.

This module owns the explicit ``--ultra-parallel --process`` entry, the shared
resource ledger, the bounded per-Clip work of one Cleanup Group and the guarded
handoff to the existing promotion publisher.  Day-wide group admission and
as-ready ordering, runtime contention handling and the bounded per-Clip work
of one Cleanup Group build on the :class:`UltraRunBoundary` interface:

* :meth:`UltraRunBoundary.try_grant` / :meth:`UltraRunBoundary.grant` obtain
  counted tool permissions for one actual child process (video encode, probe
  or repair encode; or one of the two non-video tool slots);
* :meth:`UltraRunBoundary.complete` releases a grant only for a confirmed child
  exit (or leaves it held via ``child_exited=False`` until confirmed);
* :meth:`UltraRunBoundary.retry_eligibility` answers the one-replacement rule
  for typed hardware outcomes without retrying proof/join/identity/publication
  failures;
* :meth:`UltraRunBoundary.request_stop`, :meth:`close_admission` and the stop
  properties expose hard stop and soft gate admission closure, and wake every
  waiting grant;
* :meth:`UltraRunBoundary.admit_group` / :meth:`release_group` enforce the
  bounded admitted-group window ``W = max(2, V + C)`` with space/conflict
  refusal hooks.

The processing command holds the machine-wide run token and the physical Day
Folder lease, validates the approved snapshot before reading the Day Folder,
and hands the coordinator to the existing cleanup engine so the Processing Gate
settling, recovery reconciliation, scratch sweep, note and final verdict keep
one shared order.  Each Cleanup Group is staged in neutral owned scratch,
with same-target Clips allowed to overlap within the reviewed limits; staged
output joins in source order, is proved afresh at its final name under the
scoped recording guard, and only then is the day note written and authorized
Originals recycled.
"""

from __future__ import annotations

import collections
import contextlib
import logging
import os
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import capacity_profile as cp
from . import capacity_review as cr
from . import cleanup_engine
from . import clip_normalizer
from . import folder_lease
from . import hardware_encoding as hw
from . import hardware_parallel
from . import promotion_record
from . import recording_exclusion
from .publish_common import (
    apply_day_look as _apply_day_look,
    apply_messages as _apply_messages,
    apply_records as _apply_records,
    record_still_in_ledger as _record_still_in_ledger,
    recording_hold_reason as _recording_hold_reason,
)
from . import ultra_contention
from . import ultra_staging
from .cleanup_engine import (
    NOTE_COMPLETE,
    NOTE_SKIPPED,
    NOTE_SUMMARY,
    DayCleanup,
    DayResult,
    HandoffStopRequested,
    NoteRecord,
    PersonResult,
    PromotedDay,
    StagedDay,
)

logger = logging.getLogger(__name__)

EXIT_READY = 0
EXIT_HOLD = 1
EXIT_MALFORMED = 2

NON_VIDEO_SLOTS = 2

# Run tokens kept alive for this process after unconfirmed child cleanup.
_HELD_TOKENS: List[Any] = []

# Failure kinds that can earn the single whole-group replacement on another
# already approved target.  Every proof, join, identity, recipe and publication
# failure is deliberately absent.
_REPLACEABLE_FAILURES = {
    "hardware_busy",
    "busy",
    "hardware_failure",
    "hardware",
    "codec_failure",
    "device_lost",
    "binding_lost",
}
_NOT_REPLACEABLE_FAILURES = {
    "proof",
    "proof_failed",
    "media",
    "media_failure",
    "join",
    "join_failed",
    "identity",
    "identity_changed",
    "late_original",
    "publication",
    "publish_failed",
    "stopped",
    "stop",
    "disk",
    "disk_full",
    "unsupported_recipe",
    "recipe",
    "no_recipe",
    "recording_guard",
    "permission",
}


class UltraRecipeRefused(Exception):
    """A picture-writing command was not covered by the approved target."""


class ProcessStopRequested(HandoffStopRequested):
    """Raised by a resource wait or new tool launch once a hard stop is set."""


# ---------------------------------------------------------------------------
# Stop state
# ---------------------------------------------------------------------------

class StopControl:
    """One thread-safe hard-stop state shared by dispatch and tool permits."""

    def __init__(self, *, external_check: Optional[Callable[[], bool]] = None) -> None:
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._external_check = external_check
        self._hard = False
        self._admission_closed = False
        self._reason = ""
        self._kind = ""
        self._admission_reason = ""
        self._stop_at: Optional[float] = None

    def _sync_external_locked(self) -> None:
        if self._hard or self._external_check is None:
            return
        try:
            requested = bool(self._external_check())
        except Exception as error:
            requested = True
            reason = f"the stop state could not be read ({error})"
        else:
            reason = "the cleanup stopped safely for the planned Windows reboot handoff"
        if requested:
            self._hard = True
            self._admission_closed = True
            self._reason = reason
            self._kind = "handoff"
            self._admission_reason = reason
            self._stop_at = time.monotonic()
            self._cond.notify_all()

    def request_stop(self, reason: str = "", *, kind: str = "hard") -> None:
        with self._cond:
            if not self._hard:
                self._hard = True
                self._reason = reason or "the cleanup stopped"
                self._kind = kind or "hard"
                self._stop_at = time.monotonic()
            self._admission_closed = True
            if not self._admission_reason:
                self._admission_reason = self._reason
            self._cond.notify_all()

    def close_admission(self, reason: str = "") -> None:
        with self._cond:
            self._admission_closed = True
            if not self._admission_reason:
                self._admission_reason = reason or "new group admission is closed"
            self._cond.notify_all()

    def stop_requested(self) -> bool:
        with self._cond:
            self._sync_external_locked()
            return self._hard

    def hard_stop_requested(self) -> bool:
        return self.stop_requested()

    def admission_closed(self) -> bool:
        with self._cond:
            self._sync_external_locked()
            return self._hard or self._admission_closed

    def reason(self) -> str:
        with self._cond:
            self._sync_external_locked()
            return self._reason

    def kind(self) -> str:
        with self._cond:
            self._sync_external_locked()
            return self._kind

    def admission_reason(self) -> str:
        with self._cond:
            self._sync_external_locked()
            return self._reason if self._hard else self._admission_reason

    def snapshot(self) -> dict:
        with self._cond:
            self._sync_external_locked()
            return {
                "stopped": self._hard,
                "kind": self._kind,
                "reason": self._reason,
                "admission_closed": self._hard or self._admission_closed,
                "admission_reason": (
                    self._reason if self._hard else self._admission_reason
                ),
                "at": self._stop_at,
            }

    def wait(self, timeout: float = 0.05) -> bool:
        with self._cond:
            self._sync_external_locked()
            if not self._hard:
                self._cond.wait(timeout)
                self._sync_external_locked()
            return self._hard

    def notify(self) -> None:
        with self._cond:
            self._cond.notify_all()


# ---------------------------------------------------------------------------
# Grants, completion and retry answers
# ---------------------------------------------------------------------------

@dataclass
class DispatchGrant:
    """One active or completed permission for one tool process."""

    grant_id: int
    kind: str  # "video" or "non_video"
    group: str
    task: str
    target_key: Optional[str]
    adapter_key: Optional[str]
    encoder_name: str
    started_at: float
    started_seq: int
    active: bool = True
    ended_at: Optional[float] = None
    ended_seq: Optional[int] = None
    child_exit_confirmed: bool = False
    outcome: Optional[object] = None


@dataclass(frozen=True)
class Completion:
    grant_id: int
    released: bool
    reason: str
    active_video: int
    active_nonvideo: int
    active_children: int


@dataclass(frozen=True)
class RetryEligibility:
    eligible: bool
    reason: str
    alternate_target_key: Optional[str] = None
    classification: str = ""


@dataclass(frozen=True)
class GroupAdmission:
    admitted: bool
    reason: str
    active_groups: Tuple[str, ...]
    limit: int


@dataclass
class _GrantWaiter:
    kind: str
    target_key: Optional[str]
    encoder_name: str
    group: str
    task: str
    meta: Dict[str, object]
    seq: int
    grant: Optional[DispatchGrant] = None


# ---------------------------------------------------------------------------
# Command classification and resource ledger / boundary
# ---------------------------------------------------------------------------

def _video_encoder_of_command(command: Sequence[str]) -> str:
    """Return the video encoder name for a picture-writing command, else ``""``."""
    parts = [str(part) for part in command]
    encoder = ""
    for index, token in enumerate(parts):
        if token == "-c:v" or token.startswith("-c:v:"):
            if index + 1 < len(parts):
                value = parts[index + 1]
                if value and value != "copy":
                    encoder = value
    if encoder:
        # The null sink encoder trial writes no output file; it is still a
        # probe encode and must count against the reviewed budget.
        return encoder
    return ""


def is_video_write_command(command: Sequence[str]) -> bool:
    return bool(_video_encoder_of_command(command))


class UltraRunBoundary:
    """Shared resource ledger and scheduling boundary for ultra-parallel work.

    The boundary is deliberately usable without the processing coordinator so
    tickets 10 and 11 can drive dispatch, completion, retry eligibility,
    admission and stop independently.
    """

    def __init__(
        self,
        snapshot: "cr.ApprovedSnapshot",
        *,
        stop: Optional[StopControl] = None,
        external_stop: Optional[Callable[[], bool]] = None,
        clock: Optional[Callable[[], float]] = None,
        stop_join_seconds: float = 10.0,
        contention_cooldown: float = ultra_contention.CONTENTION_COOLDOWN_SECONDS,
        gate_poll: Optional[Callable[[], None]] = None,
        merge_leftovers: bool = False,
    ) -> None:
        if not isinstance(snapshot, cr.ApprovedSnapshot):
            raise TypeError("UltraRunBoundary needs an ApprovedSnapshot")
        self.snapshot = snapshot
        self.merge_leftovers = bool(merge_leftovers)
        self.stop = stop or StopControl(external_check=external_stop)
        self._clock = clock or time.monotonic
        self.stop_join_seconds = float(stop_join_seconds)
        self.contention_cooldown = float(contention_cooldown)
        self.gate_poll = gate_poll
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._next_grant_id = 1
        self._seq = 0
        self._grants: List[DispatchGrant] = []
        self._active: List[DispatchGrant] = []
        self._last_refusal = ""
        self._peak_video = 0
        self._peak_nonvideo = 0
        self._peak_children = 0
        self._admitted_groups: List[str] = []
        self._admission_events: List[Tuple[str, str]] = []
        self._approved_total_video = int(snapshot.total_slots)
        self._total_video_limit = int(snapshot.total_slots)
        self._adapter_limits: Dict[str, int] = {
            str(key): int(value)
            for key, value in snapshot.adapter_slots.items()
            if int(value) > 0
        }
        self._target_limits: Dict[str, int] = {
            str(key): int(value)
            for key, value in snapshot.target_slots.items()
            if int(value) > 0
        }
        self._approved_adapter_limits = dict(self._adapter_limits)
        self._approved_target_limits = dict(self._target_limits)
        self._contention_domains: Dict[str, dict] = {}
        self._contention_events: List[dict] = []
        self._target_meta: Dict[str, Dict[str, object]] = {}
        for key, proved in snapshot.targets.items():
            target = proved.target
            adapter_key = cp.adapter_key(target.adapter.identity)
            box_name = str(getattr(proved, "box", "") or "")
            self._target_meta[str(key)] = {
                "target_key": str(key),
                "adapter_key": adapter_key,
                "encoder": target.encoder.name,
                "box_name": box_name,
                "target": target,
                "recipe": getattr(target, "recipe", None),
                "recipe_digest": str(getattr(proved, "recipe_digest", "") or ""),
            }
        self._shared_domains: List[dict] = []
        for domain in snapshot.shared_domains or ():
            ceiling = domain.get("ceiling")
            if ceiling is None:
                continue
            self._shared_domains.append(
                {
                    "name": str(domain.get("name", "")),
                    "ceiling": int(ceiling),
                    "target_keys": tuple(str(item) for item in domain.get("target_keys", ())),
                }
            )
        self._approved_shared_ceilings = {
            str(domain["name"]): int(domain["ceiling"])
            for domain in self._shared_domains
        }
        self.max_production_children = self._approved_total_video + NON_VIDEO_SLOTS
        self.non_video_slots = NON_VIDEO_SLOTS
        self.max_admitted_groups = max(
            2, self._approved_total_video + self.max_production_children
        )
        self._waiters: List[_GrantWaiter] = []
        self._waiter_seq = 0
        self._last_group_by_kind: Dict[str, str] = {}
        self._last_finish_subtype = ""
        self._pending_stage_kinds: Dict[str, set] = {}
        self._pending_turn_wait: Dict[str, float] = {}
        self._seen_groups: List[str] = []
        # One latched target per admitted group so groups that have not yet
        # reached their first encode do not all pick the same adapter under a
        # joint multi-adapter plan before the first grant is active.
        self._target_assignments: Dict[str, str] = {}

    # -- limits -----------------------------------------------------------
    @property
    def total_video_cap(self) -> int:
        with self._lock:
            return self._total_video_limit

    @property
    def approved_total_video_cap(self) -> int:
        return self._approved_total_video

    def target_limit(self, target_key: str) -> int:
        with self._lock:
            return int(self._target_limits.get(str(target_key), 0))

    def adapter_limit(self, adapter_key: str) -> int:
        with self._lock:
            return int(self._adapter_limits.get(str(adapter_key), 0))

    def shared_domain_limits(self) -> Tuple[dict, ...]:
        with self._lock:
            return tuple(
                {
                    "name": domain["name"],
                    "ceiling": int(domain["ceiling"]),
                    "target_keys": tuple(domain["target_keys"]),
                }
                for domain in self._shared_domains
            )

    def target_key_for(self, target: object) -> Optional[str]:
        meta = self.target_key_for_hardware_target(target)
        return meta

    def target_key_for_hardware_target(self, target: object) -> Optional[str]:
        if target is None:
            return None
        adapter = getattr(target, "adapter", None)
        encoder = getattr(target, "encoder", None)
        recipe = getattr(target, "recipe", None)
        if adapter is None or encoder is None:
            return None
        try:
            wanted_adapter = cp.adapter_key(adapter.identity)
        except Exception:
            return None
        for key, meta in self._target_meta.items():
            if meta["adapter_key"] != wanted_adapter:
                continue
            if meta["encoder"] != getattr(encoder, "name", ""):
                continue
            if recipe is not None and meta["recipe"] is not None:
                if (
                    int(getattr(meta["recipe"], "box_width", -1))
                    != int(getattr(recipe, "box_width", -2))
                    or int(getattr(meta["recipe"], "box_height", -1))
                    != int(getattr(recipe, "box_height", -2))
                ):
                    continue
            return key
        return None

    def target_for_key(self, target_key: str) -> object:
        meta = self._target_meta.get(str(target_key))
        return meta["target"] if meta is not None else None

    def target_keys(self) -> Tuple[str, ...]:
        return tuple(sorted(self._target_limits))

    def targets_for_box(self, box) -> Tuple[str, ...]:
        found = []
        for key in sorted(self._target_limits):
            target = self.target_for_key(key)
            if target is not None and hw.target_box_matches(target, box):
                found.append(key)
        return tuple(found)

    def video_headroom(self, target_key: str) -> int:
        with self._lock:
            return self._video_headroom_locked(str(target_key), "")

    def _assigned_target_counts_locked(
        self, exclude_group: str
    ) -> Tuple[List[str], List[str]]:
        exclude = str(exclude_group or "")
        keys = [
            str(key)
            for group, key in self._target_assignments.items()
            if group != exclude and str(key) in self._target_meta
        ]
        return keys, keys

    def _video_headroom_locked(
        self, target_key: str, exclude_group: str
    ) -> int:
        """Return remaining grant headroom including pending group assignments.

        A group that has latched a target but has not yet obtained its first
        video grant still reserves one place in that target, adapter, total and
        shared-domain ceilings.  Occupancy is the larger of active video grants
        and other groups' latch reservations so the same slot is not counted
        twice while a group already holds a running encode.
        """
        key = str(target_key)
        meta = self._target_meta.get(key)
        if meta is None:
            return 0
        assigned, _ = self._assigned_target_counts_locked(exclude_group)
        adapter = str(meta["adapter_key"])

        def assigned_for(predicate) -> int:
            return sum(1 for item in assigned if predicate(item))

        assigned_total = len(assigned)
        assigned_target = assigned_for(lambda item: item == key)
        assigned_adapter = assigned_for(
            lambda item: str(self._target_meta[item]["adapter_key"]) == adapter
        )
        limits = [
            max(
                0,
                self._total_video_limit
                - max(self._active_video_locked(), assigned_total),
            )
        ]
        limits.append(
            max(
                0,
                int(self._target_limits.get(key, 0))
                - max(self._active_target_locked(key), assigned_target),
            )
        )
        limits.append(
            max(
                0,
                int(self._adapter_limits.get(adapter, 0))
                - max(self._active_adapter_locked(adapter), assigned_adapter),
            )
        )
        for domain in self._shared_domains:
            if key not in domain["target_keys"]:
                continue
            assigned_domain = assigned_for(
                lambda item: item in domain["target_keys"]
            )
            limits.append(
                max(
                    0,
                    int(domain["ceiling"])
                    - max(
                        self._active_domain_locked(domain["target_keys"]),
                        assigned_domain,
                    ),
                )
            )
        for runtime in self._contention_domains.values():
            if key not in runtime["target_keys"]:
                continue
            if runtime["state"] in ("parked", "frozen"):
                limits.append(0)
            elif runtime["state"] == "trial":
                if runtime.get("trial_grant_id") is not None:
                    limits.append(0)
                else:
                    assigned_domain = assigned_for(
                        lambda item: item in runtime["target_keys"]
                    )
                    limits.append(
                        max(
                            0,
                            max(1, int(runtime.get("reduced_ceiling") or 0))
                            - max(
                                self._active_in_targets_locked(
                                    runtime["target_keys"]
                                ),
                                assigned_domain,
                            ),
                        )
                    )
        return min(limits) if limits else 0

    def assign_target_for_box(
        self, group_key: str, box
    ) -> Optional[Tuple[str, object]]:
        """Latch one target for a group, accounting for other latched groups."""
        group = str(group_key)
        with self._lock:
            candidates: List[Tuple[int, int, str, object]] = []
            for key in self.targets_for_box(box):
                if self.target_limit(key) <= 0:
                    continue
                target = self.target_for_key(key)
                if target is None:
                    continue
                family_rank = (
                    0
                    if target.codec_family == clip_normalizer.FAMILY_H265
                    else 1
                )
                headroom = self._video_headroom_locked(key, group)
                candidates.append((family_rank, -int(headroom), key, target))
            if not candidates:
                return None
            candidates.sort(key=lambda item: (item[0], item[1], item[2]))
            _rank, _headroom, key, target = candidates[0]
            self._target_assignments[group] = key
            return key, target

    def set_target_assignment(self, group_key: str, target_key: str) -> None:
        key = str(target_key)
        if key not in self._target_meta:
            return
        with self._lock:
            self._target_assignments[str(group_key)] = key

    def release_target_assignment(self, group_key: str) -> None:
        with self._lock:
            self._target_assignments.pop(str(group_key), None)

    def _lower_limit(
        self,
        table: Dict[str, int],
        keys: Iterable[str],
        new_ceiling: int,
        what: str,
    ) -> None:
        value = int(new_ceiling)
        if value < 0:
            raise ValueError("a ceiling cannot be negative")
        with self._cond:
            for key in keys:
                current = int(table.get(str(key), 0))
                if value > current:
                    raise ValueError(
                        f"cannot raise {what} '{key}' from {current} to {value}; "
                        "a runtime restriction may only lower an approved limit"
                    )
                table[str(key)] = value
            self._cond.notify_all()

    def lower_total_video_ceiling(self, new_ceiling: int) -> None:
        value = int(new_ceiling)
        if value < 0:
            raise ValueError("a ceiling cannot be negative")
        with self._cond:
            if value > self._total_video_limit:
                raise ValueError(
                    "cannot raise the approved total video ceiling; a runtime "
                    "restriction may only lower it"
                )
            self._total_video_limit = value
            self._cond.notify_all()

    def lower_target_ceiling(self, target_key: str, new_ceiling: int) -> None:
        if str(target_key) not in self._target_limits:
            raise ValueError(f"unknown approved target '{target_key}'")
        self._lower_limit(
            self._target_limits, (str(target_key),), new_ceiling, "target ceiling"
        )

    def lower_adapter_ceiling(self, adapter_key: str, new_ceiling: int) -> None:
        if str(adapter_key) not in self._adapter_limits:
            raise ValueError(f"unknown approved adapter '{adapter_key}'")
        self._lower_limit(
            self._adapter_limits, (str(adapter_key),), new_ceiling, "adapter ceiling"
        )

    def lower_shared_domain_ceiling(self, name: str, new_ceiling: int) -> None:
        value = int(new_ceiling)
        if value < 0:
            raise ValueError("a ceiling cannot be negative")
        with self._cond:
            match = None
            for domain in self._shared_domains:
                if domain["name"] == str(name):
                    match = domain
                    break
            if match is None:
                raise ValueError(f"unknown shared domain '{name}'")
            if value > int(match["ceiling"]):
                raise ValueError(
                    "cannot raise a shared-domain ceiling; a runtime restriction "
                    "may only lower it"
                )
            match["ceiling"] = value
            self._cond.notify_all()

    # -- runtime contention domains --------------------------------------
    @property
    def contention_domains(self) -> Tuple[dict, ...]:
        with self._lock:
            return tuple(
                {
                    key: (
                        sorted(value)
                        if isinstance(value, set)
                        else (
                            tuple(value)
                            if isinstance(value, (list, tuple))
                            else value
                        )
                    )
                    for key, value in domain.items()
                }
                for domain in self._contention_domains.values()
            )

    def contention_snapshot(self) -> dict:
        with self._lock:
            return {
                domain["name"]: {
                    "scope": domain["scope"],
                    "state": domain["state"],
                    "approved_ceiling": domain["approved_ceiling"],
                    "ceiling": domain["ceiling"],
                    "reduced_ceiling": domain.get("reduced_ceiling"),
                    "ready_at": domain.get("ready_at"),
                    "busy_events": domain.get("busy_events", 0),
                    "reason": domain.get("reason", ""),
                    "target_keys": tuple(domain["target_keys"]),
                }
                for domain in self._contention_domains.values()
            }

    @property
    def contention_events(self) -> Tuple[dict, ...]:
        with self._lock:
            return tuple(dict(event) for event in self._contention_events)

    @property
    def parked_domains(self) -> Tuple[str, ...]:
        with self._lock:
            return tuple(
                domain["name"]
                for domain in self._contention_domains.values()
                if domain["state"] == "parked"
            )

    def _record_contention_event_locked(self, action: str, domain: dict, **extra) -> None:
        event = {
            "at": float(self._clock()),
            "action": action,
            "domain": domain["name"],
            "scope": domain["scope"],
            "state": domain["state"],
            "ceiling": domain["ceiling"],
            "reduced_ceiling": domain.get("reduced_ceiling"),
        }
        event.update(extra)
        self._contention_events.append(event)

    def _apply_domain_ceiling_locked(self, domain: dict, value: int) -> None:
        value = max(0, int(value))
        scope = domain["scope"]
        if scope == "video":
            self._total_video_limit = min(self._approved_total_video, value)
        elif scope == "adapter":
            adapter = str(domain.get("adapter_key", ""))
            allowed = int(self._approved_adapter_limits.get(adapter, 0))
            self._adapter_limits[adapter] = min(allowed, value)
            for key in domain["target_keys"]:
                target_allowed = int(self._approved_target_limits.get(str(key), 0))
                if target_allowed > 0:
                    self._target_limits[str(key)] = min(target_allowed, value)
        elif scope == "shared":
            for name in domain.get("shared_names", ()):
                allowed = int(self._approved_shared_ceilings.get(str(name), 0))
                for item in self._shared_domains:
                    if item["name"] == str(name):
                        item["ceiling"] = min(allowed, value)
                        break
        elif scope == "target":
            for key in domain["target_keys"]:
                allowed = int(self._approved_target_limits.get(str(key), 0))
                self._target_limits[str(key)] = min(allowed, value)
        domain["ceiling"] = value

    def _affected_domain_specs_locked(
        self, grant: DispatchGrant, info: ultra_contention.HardwareFailureInfo
    ) -> List[dict]:
        hint = str(getattr(info, "scope_hint", "") or "").strip().casefold()
        key = str(grant.target_key or "")
        adapter = str(grant.adapter_key or "")
        if hint in ("unknown", "global", "all", "video", "all_video"):
            key = ""
        elif hint.startswith("shared:"):
            wanted = hint.split(":", 1)[1]
            for domain in self._shared_domains:
                if domain["name"].casefold() == wanted:
                    return [
                        {
                            "name": f"shared:{domain['name']}",
                            "scope": "shared",
                            "shared_names": (domain["name"],),
                            "target_keys": tuple(domain["target_keys"]),
                            "approved_ceiling": min(
                                int(self._approved_total_video),
                                int(self._approved_shared_ceilings.get(domain["name"], 0)),
                            ),
                        }
                    ]
        elif hint.startswith("adapter:"):
            wanted = hint.split(":", 1)[1]
            keys = tuple(
                sorted(
                    item
                    for item, meta in self._target_meta.items()
                    if str(meta["adapter_key"]).casefold() == wanted
                )
            )
            if keys:
                return [
                    {
                        "name": f"adapter:{wanted}",
                        "scope": "adapter",
                        "adapter_key": wanted,
                        "target_keys": keys,
                        "approved_ceiling": min(
                            int(self._approved_total_video),
                            int(self._approved_adapter_limits.get(wanted, 0)),
                        ),
                    }
                ]
        elif hint.startswith("target:"):
            wanted = hint.split(":", 1)[1]
            if wanted in self._target_meta:
                return [
                    {
                        "name": f"target:{wanted}",
                        "scope": "target",
                        "target_keys": (wanted,),
                        "approved_ceiling": min(
                            int(self._approved_total_video),
                            int(self._approved_target_limits.get(wanted, 0)),
                        ),
                    }
                ]
        if not key or key not in self._target_meta or not adapter:
            keys = tuple(sorted(self._target_limits))
            return [
                {
                    "name": "video:all",
                    "scope": "video",
                    "target_keys": keys,
                    "approved_ceiling": int(self._approved_total_video),
                }
            ]
        shared = [
            domain
            for domain in self._shared_domains
            if key in domain["target_keys"]
        ]
        if shared:
            names = tuple(sorted(domain["name"] for domain in shared))
            keys = tuple(
                sorted({item for domain in shared for item in domain["target_keys"]})
            )
            approved = min(
                [int(self._approved_total_video)]
                + [int(self._approved_shared_ceilings.get(name, 0)) for name in names]
            )
            return [
                {
                    "name": "shared:" + ",".join(names),
                    "scope": "shared",
                    "shared_names": names,
                    "target_keys": keys,
                    "approved_ceiling": approved,
                }
            ]
        keys = tuple(
            sorted(
                item
                for item, meta in self._target_meta.items()
                if str(meta["adapter_key"]) == adapter
            )
        )
        return [
            {
                "name": f"adapter:{adapter}",
                "scope": "adapter",
                "adapter_key": adapter,
                "target_keys": keys,
                "approved_ceiling": min(
                    int(self._approved_total_video),
                    int(self._approved_adapter_limits.get(adapter, 0)),
                ),
            }
        ]

    def _active_in_targets_locked(self, target_keys: Sequence[str]) -> int:
        wanted = {str(item) for item in target_keys}
        return sum(
            1
            for grant in self._active
            if grant.kind == "video" and str(grant.target_key) in wanted
        )

    def _park_domain_locked(self, domain: dict, reason: str) -> None:
        domain["state"] = "parked"
        domain["reason"] = reason
        domain["trial_grant_id"] = None
        self._apply_domain_ceiling_locked(domain, 0)
        self._record_contention_event_locked("parked", domain, reason=reason)

    def _handle_busy_locked(
        self, grant: DispatchGrant, info: ultra_contention.HardwareFailureInfo
    ) -> None:
        now = float(self._clock())
        key = str(grant.target_key or "")
        existing = [
            domain
            for domain in self._contention_domains.values()
            if domain.get("trial_grant_id") == grant.grant_id
            or (key and key in domain["target_keys"])
        ]
        specs = (
            [
                {
                    "name": domain["name"],
                    "scope": domain["scope"],
                    "target_keys": tuple(domain["target_keys"]),
                    "adapter_key": domain.get("adapter_key"),
                    "shared_names": tuple(domain.get("shared_names", ())),
                    "approved_ceiling": int(domain["approved_ceiling"]),
                }
                for domain in existing
            ]
            if existing
            else self._affected_domain_specs_locked(grant, info)
        )
        for spec in specs:
            name = spec["name"]
            domain = self._contention_domains.get(name)
            active = self._active_in_targets_locked(spec["target_keys"])
            if domain is not None and (
                domain.get("busy_events", 0) >= 1
                or domain["state"] in ("frozen", "trial", "parked")
            ):
                domain["busy_events"] = int(domain.get("busy_events", 0)) + 1
                self._park_domain_locked(
                    domain,
                    "the resource domain refused again after its one counted "
                    f"trial ({info.detail})",
                )
                continue
            if domain is None:
                domain = {
                    "name": name,
                    "scope": spec["scope"],
                    "target_keys": tuple(spec["target_keys"]),
                    "adapter_key": spec.get("adapter_key"),
                    "shared_names": tuple(spec.get("shared_names", ())),
                    "approved_ceiling": max(1, int(spec["approved_ceiling"])),
                    "ceiling": int(spec["approved_ceiling"]),
                    "reduced_ceiling": 0,
                    "state": "open",
                    "ready_at": None,
                    "failed_at": None,
                    "busy_events": 0,
                    "trial_grant_id": None,
                    "reason": "",
                }
                self._contention_domains[name] = domain
            # The failing grant is still active while its outcome is observed,
            # so this count is the active/peak concurrency at refusal.
            peak = max(1, active)
            reduced = max(
                0,
                min(int(domain["approved_ceiling"]), peak) - 1,
            )
            domain["busy_events"] = int(domain.get("busy_events", 0)) + 1
            domain["state"] = "frozen"
            domain["failed_at"] = now
            domain["ready_at"] = now + self.contention_cooldown
            domain["reduced_ceiling"] = reduced
            domain["reason"] = info.detail
            domain["trial_grant_id"] = None
            self._apply_domain_ceiling_locked(domain, reduced)
            self._record_contention_event_locked(
                "frozen",
                domain,
                peak_active=peak,
                revised_to=reduced,
                reason=info.detail,
                grant_id=grant.grant_id,
            )

    def _park_for_failure_locked(
        self, grant: DispatchGrant, info: ultra_contention.HardwareFailureInfo
    ) -> None:
        if info.kind == ultra_contention.CODEC_FAILED:
            key = str(grant.target_key or "")
            if not key or key not in self._target_meta:
                return
            name = f"target:{key}"
            domain = self._contention_domains.get(name)
            if domain is None:
                domain = {
                    "name": name,
                    "scope": "target",
                    "target_keys": (key,),
                    "approved_ceiling": max(
                        1, int(self._approved_target_limits.get(key, 0))
                    ),
                    "ceiling": int(self._approved_target_limits.get(key, 0)),
                    "reduced_ceiling": 0,
                    "state": "open",
                    "ready_at": None,
                    "failed_at": float(self._clock()),
                    "busy_events": 0,
                    "trial_grant_id": None,
                    "reason": "",
                }
                self._contention_domains[name] = domain
            domain["reason"] = info.detail
            self._park_domain_locked(domain, info.detail)
            return
        for spec in self._affected_domain_specs_locked(grant, info):
            name = spec["name"]
            domain = self._contention_domains.get(name)
            if domain is None:
                domain = {
                    "name": name,
                    "scope": spec["scope"],
                    "target_keys": tuple(spec["target_keys"]),
                    "adapter_key": spec.get("adapter_key"),
                    "shared_names": tuple(spec.get("shared_names", ())),
                    "approved_ceiling": max(1, int(spec["approved_ceiling"])),
                    "ceiling": int(spec["approved_ceiling"]),
                    "reduced_ceiling": 0,
                    "state": "open",
                    "ready_at": None,
                    "failed_at": float(self._clock()),
                    "busy_events": 0,
                    "trial_grant_id": None,
                    "reason": "",
                }
                self._contention_domains[name] = domain
            domain["reason"] = info.detail
            self._park_domain_locked(domain, info.detail)

    def _observe_tool_outcome_locked(
        self, grant: DispatchGrant, outcome: object
    ) -> Optional[ultra_contention.HardwareFailureInfo]:
        if grant.kind != "video":
            return None
        info = ultra_contention.classify_outcome(outcome)
        if info is None:
            return None
        if info.contention or info.kind == ultra_contention.BUSY:
            self._handle_busy_locked(grant, info)
        else:
            self._park_for_failure_locked(grant, info)
        return info

    def _conclude_trial_locked(
        self,
        grant: DispatchGrant,
        info: Optional[ultra_contention.HardwareFailureInfo],
    ) -> None:
        for domain in self._contention_domains.values():
            if domain.get("trial_grant_id") != grant.grant_id:
                continue
            domain["trial_grant_id"] = None
            if domain["state"] != "trial":
                continue
            if info is None:
                # The trial child ran and finished without another refusal:
                # keep the reduced ceiling for this invocation.
                domain["state"] = "open"
                self._record_contention_event_locked(
                    "trial_succeeded", domain, grant_id=grant.grant_id
                )
            elif info.kind == ultra_contention.CODEC_FAILED:
                domain["state"] = "open"
                self._record_contention_event_locked(
                    "trial_succeeded", domain, grant_id=grant.grant_id
                )

    def _domain_grant_refusal_locked(self, target_key: str) -> str:
        key = str(target_key)
        now = float(self._clock())
        for domain in self._contention_domains.values():
            if key not in domain["target_keys"]:
                continue
            state = domain["state"]
            if state == "parked":
                return (
                    f"the resource domain '{domain['name']}' is parked for this "
                    f"run after {domain.get('reason') or 'a hardware refusal'}"
                )
            if state == "frozen":
                ready_at = float(domain.get("ready_at") or 0.0)
                if now < ready_at:
                    remaining = ready_at - now
                    return (
                        f"the resource domain '{domain['name']}' is frozen after "
                        "external contention; "
                        f"{remaining:.1f} more seconds of cooldown remain"
                    )
                trial_cap = max(1, int(domain.get("reduced_ceiling") or 0))
                active = self._active_in_targets_locked(domain["target_keys"])
                if active >= trial_cap:
                    return (
                        f"the resource domain '{domain['name']}' is waiting for "
                        "its healthy children to drain before one counted trial"
                    )
                domain["state"] = "trial"
                domain["trial_grant_id"] = None
                self._apply_domain_ceiling_locked(domain, trial_cap)
                self._record_contention_event_locked("trial_allowed", domain)
                state = "trial"
            if state == "trial":
                if domain.get("trial_grant_id") is not None:
                    return (
                        f"the resource domain '{domain['name']}' already has "
                        "its one counted trial child running"
                    )
            elif state == "open":
                if domain.get("busy_events", 0) == 1 and domain.get("reduced_ceiling") is not None:
                    # After a successful trial the reduced tables apply
                    # normally; no extra domain-level block is needed.
                    pass
        return ""

    def _mark_trial_grant_locked(self, grant: DispatchGrant) -> None:
        if grant.kind != "video" or not grant.target_key:
            return
        key = str(grant.target_key)
        for domain in self._contention_domains.values():
            if (
                domain["state"] == "trial"
                and domain.get("trial_grant_id") is None
                and key in domain["target_keys"]
            ):
                domain["trial_grant_id"] = grant.grant_id
                self._record_contention_event_locked(
                    "trial_started", domain, grant_id=grant.grant_id
                )

    def _target_runtime_available_locked(self, target_key: str) -> bool:
        key = str(target_key)
        if key not in self._target_meta:
            return False
        meta = self._target_meta[key]
        adapter = str(meta["adapter_key"])
        for domain in self._contention_domains.values():
            if key in domain["target_keys"] and domain["state"] == "parked":
                return False
        recovering = any(
            key in domain["target_keys"]
            and domain["state"] in ("frozen", "trial")
            and int(domain.get("approved_ceiling") or 0) > 0
            for domain in self._contention_domains.values()
        )
        if recovering:
            return (
                int(self._approved_target_limits.get(key, 0)) > 0
                and int(self._approved_adapter_limits.get(adapter, 0)) > 0
                and int(self._approved_total_video) > 0
            )
        if int(self._target_limits.get(key, 0)) <= 0:
            return False
        if int(self._adapter_limits.get(adapter, 0)) <= 0:
            return False
        if int(self._total_video_limit) <= 0:
            return False
        for domain in self._shared_domains:
            if key in domain["target_keys"] and int(domain["ceiling"]) <= 0:
                return False
        return True

    def report_hardware_failure(self, target_key: str, info) -> None:
        """Apply a typed hardware failure (binding/codec/device) to its domain.

        Busy outcomes are observed when their child grant is completed.  This
        entry lets the group coordinator apply binding/adapter/codec outcomes
        that were collected as immutable failure evidence after the child
        already exited.
        """
        key = str(target_key or "")
        meta = self._target_meta.get(key)
        if meta is None or info is None:
            return
        if getattr(info, "kind", "") == ultra_contention.BUSY:
            return
        with self._cond:
            synthetic = DispatchGrant(
                grant_id=-1,
                kind="video",
                group="",
                task="outcome",
                target_key=key,
                adapter_key=str(meta["adapter_key"]),
                encoder_name=str(meta["encoder"]),
                started_at=float(self._clock()),
                started_seq=-1,
            )
            self._park_for_failure_locked(synthetic, info)
            self._cond.notify_all()

    def _poll_gate(self) -> None:
        callback = self.gate_poll
        if callback is None:
            return
        try:
            callback()
        except Exception:
            pass

    def active_for_group(self, group: str) -> int:
        with self._lock:
            return sum(
                1 for grant in self._active if str(grant.group) == str(group)
            )

    # -- active counts ----------------------------------------------------
    def _active_video_locked(self) -> int:
        return sum(1 for grant in self._active if grant.kind == "video")

    def _active_nonvideo_locked(self) -> int:
        return sum(1 for grant in self._active if grant.kind == "non_video")

    def _active_target_locked(self, target_key: str) -> int:
        return sum(
            1
            for grant in self._active
            if grant.kind == "video" and grant.target_key == str(target_key)
        )

    def _active_adapter_locked(self, adapter_key: str) -> int:
        return sum(
            1
            for grant in self._active
            if grant.kind == "video" and grant.adapter_key == str(adapter_key)
        )

    def _active_domain_locked(self, keys: Sequence[str]) -> int:
        wanted = set(keys)
        return sum(
            1
            for grant in self._active
            if grant.kind == "video" and grant.target_key in wanted
        )

    @property
    def active_video(self) -> int:
        with self._lock:
            return self._active_video_locked()

    @property
    def active_nonvideo(self) -> int:
        with self._lock:
            return self._active_nonvideo_locked()

    @property
    def active_children(self) -> int:
        with self._lock:
            return len(self._active)

    @property
    def peak_video(self) -> int:
        with self._lock:
            return self._peak_video

    @property
    def peak_nonvideo(self) -> int:
        with self._lock:
            return self._peak_nonvideo

    @property
    def peak_children(self) -> int:
        with self._lock:
            return self._peak_children

    @property
    def grants(self) -> Tuple[DispatchGrant, ...]:
        with self._lock:
            return tuple(self._grants)

    @property
    def active_grants(self) -> Tuple[DispatchGrant, ...]:
        with self._lock:
            return tuple(self._active)

    @property
    def last_refusal(self) -> str:
        with self._lock:
            return self._last_refusal

    @property
    def admitted_groups(self) -> Tuple[str, ...]:
        with self._lock:
            return tuple(self._admitted_groups)

    # -- grant checks -----------------------------------------------------
    def _video_refusal_locked(self, target_key: str, encoder_name: str) -> str:
        key = str(target_key)
        meta = self._target_meta.get(key)
        if meta is None:
            return f"target '{key}' is not one of the approved targets"
        if encoder_name and str(meta["encoder"]) != str(encoder_name):
            return (
                f"the requested encoder '{encoder_name}' does not match approved "
                f"target '{key}' ({meta['encoder']})"
            )
        domain_refusal = self._domain_grant_refusal_locked(key)
        if domain_refusal:
            return domain_refusal
        if len(self._active) >= self.max_production_children:
            return (
                f"all {self.max_production_children} production child slots are "
                "in use"
            )
        if self._active_video_locked() >= self._total_video_limit:
            return (
                f"the total video ceiling {self._total_video_limit} is in use"
            )
        target_limit = int(self._target_limits.get(key, 0))
        if self._active_target_locked(key) >= target_limit:
            return f"the target ceiling {target_limit} for '{key}' is in use"
        adapter = str(meta["adapter_key"])
        adapter_limit = int(self._adapter_limits.get(adapter, 0))
        if self._active_adapter_locked(adapter) >= adapter_limit:
            return (
                f"the physical adapter ceiling {adapter_limit} for '{adapter}' "
                "is in use"
            )
        for domain in self._shared_domains:
            if key not in domain["target_keys"]:
                continue
            active = self._active_domain_locked(domain["target_keys"])
            if active >= int(domain["ceiling"]):
                return (
                    f"the shared-domain ceiling {domain['ceiling']} for "
                    f"'{domain['name']}' is in use"
                )
        return ""

    def _nonvideo_refusal_locked(self) -> str:
        if len(self._active) >= self.max_production_children:
            return (
                f"all {self.max_production_children} production child slots are "
                "in use"
            )
        if self._active_nonvideo_locked() >= self.non_video_slots:
            return (
                f"all {self.non_video_slots} non-video tool slots are in use"
            )
        return ""

    def _grant_locked(
        self,
        kind: str,
        *,
        target_key: Optional[str],
        group: str,
        task: str,
    ) -> Tuple[Optional[DispatchGrant], str]:
        if kind == "video":
            meta = self._target_meta.get(str(target_key)) if target_key else None
            refusal = self._video_refusal_locked(
                str(target_key or ""), str(meta["encoder"]) if meta else ""
            )
            if refusal:
                return None, refusal
        elif kind == "non_video":
            refusal = self._nonvideo_refusal_locked()
            if refusal:
                return None, refusal
        else:
            return None, f"unknown grant kind '{kind}'"
        self._seq += 1
        meta = self._target_meta.get(str(target_key)) if target_key else None
        grant = DispatchGrant(
            grant_id=self._next_grant_id,
            kind=kind,
            group=group,
            task=task,
            target_key=str(target_key) if target_key else None,
            adapter_key=str(meta["adapter_key"]) if meta else None,
            encoder_name=str(meta["encoder"]) if meta else "",
            started_at=float(self._clock()),
            started_seq=self._seq,
        )
        self._next_grant_id += 1
        self._grants.append(grant)
        self._active.append(grant)
        self._mark_trial_grant_locked(grant)
        if kind == "video":
            self._peak_video = max(self._peak_video, self._active_video_locked())
        else:
            self._peak_nonvideo = max(
                self._peak_nonvideo, self._active_nonvideo_locked()
            )
        self._peak_children = max(self._peak_children, len(self._active))
        return grant, ""

    def try_grant(
        self,
        kind: str,
        *,
        target_key: Optional[str] = None,
        group: str = "",
        task: str = "",
        encoder_name: str = "",
        meta: Optional[Mapping[str, object]] = None,
    ) -> Optional[DispatchGrant]:
        self._poll_gate()
        with self._cond:
            self._sync_stop_locked()
            if self.stop.snapshot()["stopped"]:
                self._last_refusal = self.stop.reason() or "the cleanup stopped"
                return None
            if kind == "video" and encoder_name:
                meta_info = self._target_meta.get(str(target_key or ""))
                if meta_info is not None and meta_info["encoder"] != encoder_name:
                    self._last_refusal = (
                        f"the requested encoder '{encoder_name}' does not match "
                        f"approved target '{target_key}'"
                    )
                    return None
            if group:
                self._remember_group_locked(group)
            grant, refusal = self._grant_locked(
                kind, target_key=target_key, group=group, task=task
            )
            if grant is None:
                self._last_refusal = refusal
                return None
            return grant

    def _remember_group_locked(self, group: str) -> None:
        key = str(group)
        if key and key not in self._seen_groups:
            self._seen_groups.append(key)

    def _group_ring_locked(self) -> List[str]:
        ring: List[str] = []
        for key in list(self._admitted_groups) + list(self._seen_groups):
            if key not in ring:
                ring.append(key)
        return ring

    def _waiter_feasible_locked(self, waiter: _GrantWaiter) -> bool:
        if waiter.kind == "video":
            meta = self._target_meta.get(str(waiter.target_key or ""))
            if meta is None:
                return False
            refusal = self._video_refusal_locked(
                str(waiter.target_key or ""), str(meta["encoder"])
            )
            return not refusal
        if waiter.kind == "non_video":
            return not self._nonvideo_refusal_locked()
        return False

    def _waiter_order_key_locked(self, waiter: _GrantWaiter) -> tuple:
        order = waiter.meta.get("order") if isinstance(waiter.meta, dict) else None
        try:
            order_key = tuple(order) if order is not None else ()
        except TypeError:
            order_key = ()
        return (order_key, waiter.seq)

    def _grant_waiter_locked(self, waiter: _GrantWaiter) -> bool:
        if waiter in self._waiters:
            self._waiters.remove(waiter)
        grant, refusal = self._grant_locked(
            waiter.kind,
            target_key=waiter.target_key,
            group=waiter.group,
            task=waiter.task,
        )
        if grant is None:
            self._last_refusal = refusal
            # Put it back at the front so the next check does not lose it.
            self._waiters.insert(0, waiter)
            return False
        waiter.grant = grant
        if waiter.group:
            self._last_group_by_kind[waiter.kind] = waiter.group
        for key in list(self._pending_turn_wait):
            if key.endswith(":" + str(waiter.group)):
                self._pending_turn_wait.pop(key, None)
        if waiter.kind == "non_video":
            priority = str(waiter.meta.get("priority", "")) if isinstance(waiter.meta, dict) else ""
            subtype = str(waiter.meta.get("subtype", "")) if isinstance(waiter.meta, dict) else ""
            if priority == "final_proof" or subtype == "publish":
                self._last_finish_subtype = "publish"
            elif priority == "finish" or subtype == "join":
                self._last_finish_subtype = "join"
        self._cond.notify_all()
        return True

    def _pick_for_kind_locked(
        self, kind: str, feasible: Sequence[_GrantWaiter]
    ) -> Optional[_GrantWaiter]:
        if not feasible:
            return None
        ring = self._group_ring_locked()
        if not ring:
            ring = sorted({waiter.group for waiter in feasible})
        # Include any group that has a waiter but was not admitted/seen yet.
        for waiter in feasible:
            if waiter.group not in ring:
                ring.append(waiter.group)
        cursor = self._last_group_by_kind.get(kind, "")
        if cursor in ring:
            start = (ring.index(cursor) + 1) % len(ring)
        else:
            start = 0
        all_waiters = [waiter for waiter in self._waiters if waiter.kind == kind]
        for offset in range(len(ring)):
            group_key = ring[(start + offset) % len(ring)]
            group_feasible = [w for w in feasible if w.group == group_key]
            if group_feasible:
                return min(group_feasible, key=self._waiter_order_key_locked)
            pending = group_key in self._pending_stage_kinds and kind in self._pending_stage_kinds.get(group_key, set())
            if not pending:
                continue
            has_waiter = any(w.group == group_key for w in all_waiters)
            if not has_waiter:
                if kind != "video":
                    # Non-video waiters are either runnable now or not; a group
                    # between non-video stages must not block others' slots.
                    continue
                # If this group already has a video child running, its current
                # work is using its turn; do not hold up another group waiting
                # for a second request that may never come.
                if any(
                    grant.group == group_key and grant.kind == kind
                    for grant in self._active
                ):
                    self._pending_turn_wait.pop(kind + ":" + group_key, None)
                    continue
                # This group still has work that may need video; keep its turn
                # open briefly so another group cannot take the slot twice.
                # If the group is itself held on an unrelated long child, do
                # not block compatible idle capacity without bound.
                wait_key = kind + ":" + group_key
                started = self._pending_turn_wait.setdefault(
                    wait_key, time.monotonic()
                )
                if time.monotonic() - started >= 0.5:
                    self._pending_turn_wait.pop(wait_key, None)
                    continue
                return None
            # It asked but none of its requests fit right now: skip it so a
            # different group can use an available compatible capacity.
        return None

    def _choose_waiter_locked(self) -> Optional[_GrantWaiter]:
        feasible = [w for w in self._waiters if self._waiter_feasible_locked(w)]
        if not feasible:
            return None
        # Ready joins and final-name proofs outrank fresh non-video production.
        finishing = [
            w
            for w in feasible
            if w.kind == "non_video"
            and (
                str((w.meta or {}).get("priority", "")) in ("finish", "final_proof")
                or str((w.meta or {}).get("subtype", "")) in ("join", "publish")
            )
        ]
        if finishing:
            publish_waiters = [
                w
                for w in finishing
                if str((w.meta or {}).get("priority", "")) == "final_proof"
                or str((w.meta or {}).get("subtype", "")) == "publish"
            ]
            join_waiters = [w for w in finishing if w not in publish_waiters]
            if publish_waiters and join_waiters:
                pool = join_waiters if self._last_finish_subtype == "publish" else publish_waiters
            else:
                pool = finishing
            picked = self._pick_for_kind_locked("non_video", pool)
            if picked is not None:
                return picked
        video_pick = self._pick_for_kind_locked(
            "video", [w for w in feasible if w.kind == "video"]
        )
        nonvideo_fresh = [
            w
            for w in feasible
            if w.kind == "non_video" and w not in finishing
        ]
        nonvideo_pick = self._pick_for_kind_locked("non_video", nonvideo_fresh)
        picks = [w for w in (video_pick, nonvideo_pick) if w is not None]
        if not picks:
            return None
        return min(picks, key=lambda waiter: waiter.seq)

    def _dispatch_waiters_locked(self) -> None:
        while self._waiters:
            if self.stop.snapshot()["stopped"]:
                return
            waiter = self._choose_waiter_locked()
            if waiter is None:
                return
            if not self._grant_waiter_locked(waiter):
                return

    def grant(
        self,
        kind: str,
        *,
        target_key: Optional[str] = None,
        group: str = "",
        task: str = "",
        encoder_name: str = "",
        meta: Optional[Mapping[str, object]] = None,
    ) -> DispatchGrant:
        meta_dict = dict(meta or {}) if isinstance(meta, Mapping) else {}
        group_key = str(group or "")
        task_name = str(meta_dict.get("task") or task or "")
        waiter: Optional[_GrantWaiter] = None
        try:
            while True:
                self._poll_gate()
                with self._cond:
                    self._sync_stop_locked()
                    if self.stop.snapshot()["stopped"]:
                        raise ProcessStopRequested(
                            self.stop.reason() or "the cleanup stopped"
                        )
                    if kind == "video" and encoder_name:
                        meta_info = self._target_meta.get(str(target_key or ""))
                        if meta_info is not None and meta_info["encoder"] != encoder_name:
                            raise UltraRecipeRefused(
                                f"the requested encoder '{encoder_name}' does not "
                                f"match approved target '{target_key}'"
                            )
                    if group_key:
                        self._remember_group_locked(group_key)
                    if waiter is None:
                        self._waiter_seq += 1
                        waiter = _GrantWaiter(
                            kind=kind,
                            target_key=str(target_key) if target_key else None,
                            encoder_name=str(encoder_name or ""),
                            group=group_key,
                            task=task_name,
                            meta=meta_dict,
                            seq=self._waiter_seq,
                        )
                        self._waiters.append(waiter)
                    self._dispatch_waiters_locked()
                    if waiter.grant is not None:
                        return waiter.grant
                    self._cond.wait(0.05)
        finally:
            if waiter is not None:
                with self._cond:
                    if waiter in self._waiters:
                        self._waiters.remove(waiter)

    def _sync_stop_locked(self) -> None:
        # StopControl has its own lock; reading its snapshot is safe here and
        # lets external reboot/stop state wake waiting grants.
        self.stop.stop_requested()

    def _release_locked(
        self,
        grant: DispatchGrant,
        *,
        outcome: object,
        child_exit_confirmed: bool,
    ) -> Completion:
        if grant not in self._active:
            return Completion(
                grant_id=grant.grant_id,
                released=False,
                reason="the grant is not active (already completed)",
                active_video=self._active_video_locked(),
                active_nonvideo=self._active_nonvideo_locked(),
                active_children=len(self._active),
            )
        if child_exit_confirmed is not True:
            grant.child_exit_confirmed = False
            return Completion(
                grant_id=grant.grant_id,
                released=False,
                reason=(
                    "child exit was not confirmed, so the permits stay held"
                ),
                active_video=self._active_video_locked(),
                active_nonvideo=self._active_nonvideo_locked(),
                active_children=len(self._active),
            )
        info = self._observe_tool_outcome_locked(grant, outcome)
        self._conclude_trial_locked(grant, info)
        self._active.remove(grant)
        grant.active = False
        grant.child_exit_confirmed = True
        grant.outcome = outcome
        grant.ended_at = float(self._clock())
        self._seq += 1
        grant.ended_seq = self._seq
        self._cond.notify_all()
        self._dispatch_waiters_locked()
        return Completion(
            grant_id=grant.grant_id,
            released=True,
            reason="",
            active_video=self._active_video_locked(),
            active_nonvideo=self._active_nonvideo_locked(),
            active_children=len(self._active),
        )

    def complete(
        self,
        grant: DispatchGrant,
        *,
        outcome: object = None,
        child_exited: bool = True,
    ) -> Completion:
        with self._cond:
            return self._release_locked(
                grant,
                outcome=outcome,
                child_exit_confirmed=child_exited is True,
            )

    def confirm_child_exit(
        self, grant: DispatchGrant, *, outcome: object = None
    ) -> Completion:
        with self._cond:
            return self._release_locked(
                grant, outcome=outcome, child_exit_confirmed=True
            )

    # -- command wrapper --------------------------------------------------
    def _validate_video_target(
        self, target_key: str, encoder_name: str, command: Sequence[str]
    ):
        meta = self._target_meta.get(str(target_key))
        if meta is None:
            raise UltraRecipeRefused(
                f"the approved target '{target_key}' is unavailable, so no "
                "video encode may run"
            )
        if str(meta["encoder"]) != str(encoder_name):
            raise UltraRecipeRefused(
                f"the command's encoder '{encoder_name}' is not the latched "
                f"approved encoder '{meta['encoder']}' for '{target_key}'"
            )
        target = meta["target"]
        parts = [str(part) for part in command]
        approved_digest = str(meta.get("recipe_digest", "") or "")
        if (
            not approved_digest
            or hw.production_recipe_digest(target) != approved_digest
        ):
            raise UltraRecipeRefused(
                "the approved target's canonical production recipe identity "
                "does not match the reviewed snapshot"
            )
        problem = hw.production_command_problem(target, parts)
        if problem:
            raise UltraRecipeRefused(problem)

    def wrap_tool_runner(
        self,
        runner: Callable,
        *,
        target_key_getter: Optional[Callable[[], Optional[str]]] = None,
        group_getter: Optional[Callable[[], str]] = None,
        meta_getter: Optional[Callable[[], Optional[Mapping[str, object]]]] = None,
        task: str = "tool",
        exit_confirmer: Optional[Callable[[Optional[BaseException]], bool]] = None,
    ) -> Callable:
        """Wrap one raw tool call so its child always holds a counted grant."""

        def wrapped(command, *args, **kwargs):
            encoder = _video_encoder_of_command(command)
            try:
                group = str(group_getter()) if group_getter is not None else ""
            except Exception:
                group = ""
            meta = None
            if meta_getter is not None:
                try:
                    meta = meta_getter()
                except Exception:
                    meta = None
            if encoder:
                target_key = None
                if target_key_getter is not None:
                    try:
                        target_key = target_key_getter()
                    except Exception:
                        target_key = None
                if not target_key:
                    raise UltraRecipeRefused(
                        "a video-writing command has no latched approved target, "
                        "so no software encoder or uncounted write may run"
                    )
                self._validate_video_target(str(target_key), encoder, command)
                grant = self.grant(
                    "video",
                    target_key=str(target_key),
                    group=group,
                    task=task,
                    encoder_name=encoder,
                    meta=meta,
                )
            else:
                grant = self.grant(
                    "non_video", group=group, task=task, meta=meta
                )
            outcome = None
            error: Optional[BaseException] = None
            confirmed = True
            try:
                outcome = runner(command, *args, **kwargs)
                return outcome
            except BaseException as exc:
                error = exc
                raise
            finally:
                if exit_confirmer is not None:
                    try:
                        confirmed = bool(exit_confirmer(error))
                    except Exception:
                        confirmed = False
                # The synchronous runner contract returns only after its child
                # exited and was reaped; a spawn failure created no child.
                self.complete(
                    grant,
                    outcome=outcome if error is None else error,
                    child_exited=confirmed,
                )

        return wrapped

    def wrap_plain_runner(
        self,
        runner: Callable,
        *,
        group_getter: Optional[Callable[[], str]] = None,
        meta_getter: Optional[Callable[[], Optional[Mapping[str, object]]]] = None,
        task: str = "tool",
    ) -> Callable:
        """Wrap a non-command helper (for example a shape read) as non-video."""

        def wrapped(*args, **kwargs):
            try:
                group = str(group_getter()) if group_getter is not None else ""
            except Exception:
                group = ""
            meta = None
            if meta_getter is not None:
                try:
                    meta = meta_getter()
                except Exception:
                    meta = None
            grant = self.grant("non_video", group=group, task=task, meta=meta)
            outcome = None
            error: Optional[BaseException] = None
            try:
                outcome = runner(*args, **kwargs)
                return outcome
            except BaseException as exc:
                error = exc
                raise
            finally:
                self.complete(
                    grant,
                    outcome=outcome if error is None else error,
                    child_exited=True,
                )

        return wrapped

    # -- group admission --------------------------------------------------
    def admit_group(
        self,
        group_key: str,
        *,
        space_ok: bool = True,
        conflicts: bool = False,
    ) -> GroupAdmission:
        key = str(group_key)
        with self._cond:
            self._sync_stop_locked()
            stop_state = self.stop.snapshot()
            if stop_state["stopped"]:
                reason = stop_state["reason"] or "the cleanup stopped"
                self._admission_events.append((key, f"denied stop: {reason}"))
                return GroupAdmission(
                    False, reason, tuple(self._admitted_groups), self.max_admitted_groups
                )
            if stop_state["admission_closed"]:
                reason = (
                    stop_state["admission_reason"]
                    or "new group admission is closed"
                )
                self._admission_events.append((key, f"denied closed: {reason}"))
                return GroupAdmission(
                    False, reason, tuple(self._admitted_groups), self.max_admitted_groups
                )
            if conflicts:
                reason = "its paths, folders or destination conflict with another admitted group"
                self._admission_events.append((key, f"denied conflict: {reason}"))
                return GroupAdmission(
                    False, reason, tuple(self._admitted_groups), self.max_admitted_groups
                )
            if not space_ok:
                reason = "the reserved disk space for this group is not available"
                self._admission_events.append((key, f"denied space: {reason}"))
                return GroupAdmission(
                    False, reason, tuple(self._admitted_groups), self.max_admitted_groups
                )
            if key in self._admitted_groups:
                return GroupAdmission(
                    True, "", tuple(self._admitted_groups), self.max_admitted_groups
                )
            if len(self._admitted_groups) >= self.max_admitted_groups:
                reason = (
                    f"the admitted-group window {self.max_admitted_groups} is full"
                )
                self._admission_events.append((key, f"denied window: {reason}"))
                return GroupAdmission(
                    False, reason, tuple(self._admitted_groups), self.max_admitted_groups
                )
            self._admitted_groups.append(key)
            self._remember_group_locked(key)
            self._pending_stage_kinds[key] = {"video", "non_video"}
            self._admission_events.append((key, "admitted"))
            return GroupAdmission(
                True, "", tuple(self._admitted_groups), self.max_admitted_groups
            )

    def release_group(self, group_key: str) -> bool:
        key = str(group_key)
        with self._cond:
            if key not in self._admitted_groups:
                return False
            self._admitted_groups.remove(key)
            self._pending_stage_kinds.pop(key, None)
            self._target_assignments.pop(key, None)
            self._admission_events.append((key, "released"))
            self._cond.notify_all()
            self._dispatch_waiters_locked()
            return True

    def set_stage_group_pending(
        self, group_key: str, kinds: Iterable[str]
    ) -> None:
        key = str(group_key)
        with self._cond:
            self._pending_stage_kinds[key] = {
                str(kind) for kind in kinds if str(kind) in ("video", "non_video")
            }
            for turn_key in list(self._pending_turn_wait):
                if turn_key.endswith(":" + key):
                    self._pending_turn_wait.pop(turn_key, None)
            self._cond.notify_all()
            self._dispatch_waiters_locked()

    def finish_stage_group(self, group_key: str) -> None:
        key = str(group_key)
        with self._cond:
            self._pending_stage_kinds.pop(key, None)
            for turn_key in list(self._pending_turn_wait):
                if turn_key.endswith(":" + key):
                    self._pending_turn_wait.pop(turn_key, None)
            self._cond.notify_all()
            self._dispatch_waiters_locked()

    @property
    def admission_events(self) -> Tuple[Tuple[str, str], ...]:
        with self._lock:
            return tuple(self._admission_events)

    # -- stop -------------------------------------------------------------
    def request_stop(self, reason: str = "", *, kind: str = "hard") -> None:
        self.stop.request_stop(reason, kind=kind)
        self.stop.notify()
        with self._cond:
            self._cond.notify_all()

    def close_admission(self, reason: str = "") -> None:
        self.stop.close_admission(reason)
        with self._cond:
            self._cond.notify_all()

    @property
    def stop_requested(self) -> bool:
        return self.stop.stop_requested()

    @property
    def hard_stop_requested(self) -> bool:
        return self.stop.hard_stop_requested()

    def stop_reason(self) -> str:
        return self.stop.reason()

    def stop_kind(self) -> str:
        return self.stop.kind()

    def stop_snapshot(self) -> dict:
        return self.stop.snapshot()

    # -- retry eligibility -----------------------------------------------
    def retry_eligibility(
        self,
        failure_kind: str,
        *,
        attempt_number: int = 1,
        replacement_attempted: bool = False,
        target_key: Optional[str] = None,
        available_target_keys: Optional[Iterable[str]] = None,
        failed_target_keys: Iterable[str] = (),
    ) -> RetryEligibility:
        kind = str(failure_kind or "").strip().lower().replace("-", "_")
        if self.stop.stop_requested():
            return RetryEligibility(
                False, "the run is stopping, so no replacement may start", classification=kind
            )
        if kind in _NOT_REPLACEABLE_FAILURES:
            return RetryEligibility(
                False,
                f"a {kind} failure does not qualify for a replacement attempt",
                classification=kind,
            )
        if kind not in _REPLACEABLE_FAILURES:
            return RetryEligibility(
                False,
                f"failure kind '{failure_kind}' is not an eligible hardware failure",
                classification=kind,
            )
        if attempt_number >= 2 or replacement_attempted:
            return RetryEligibility(
                False,
                "a group gets at most one whole-group replacement",
                classification=kind,
            )
        if available_target_keys is None:
            candidates = list(self._target_limits)
        else:
            candidates = list(available_target_keys)
        unavailable = set(failed_target_keys or ())
        if target_key is not None:
            unavailable.add(str(target_key))
        with self._lock:
            alternates = [
                key
                for key in sorted(set(str(item) for item in candidates))
                if key not in unavailable
                and self._target_runtime_available_locked(key)
            ]
        if not alternates:
            return RetryEligibility(
                False,
                "no other already approved target is available for a replacement",
                classification=kind,
            )
        # Prefer H.265 among approved alternates, then stable target key.
        h265 = [
            key
            for key in alternates
            if str(self._target_meta[key]["target"].codec_family)
            == clip_normalizer.FAMILY_H265
        ]
        chosen = (h265 or alternates)[0]
        return RetryEligibility(
            True,
            "one whole-group replacement on another already approved target is allowed",
            alternate_target_key=chosen,
            classification=kind,
        )


# ---------------------------------------------------------------------------
# Bounded per-Clip and per-Unit tasks
# ---------------------------------------------------------------------------

def _run_tasks_bounded(
    tasks: Sequence[Callable[[], object]],
    *,
    max_workers: int,
    boundary: UltraRunBoundary,
    reap_children: Callable[[], None],
    join_timeout: Optional[float] = None,
) -> Tuple[List[object], List[Optional[BaseException]], bool]:
    """Run *tasks* on at most *max_workers* threads; never per-task futures.

    Returns (results, errors, all_threads_stopped).  When a hard stop is seen,
    the owned children are stopped/reaped once and no further task starts.
    """
    results: List[object] = [None] * len(tasks)
    errors: List[Optional[BaseException]] = [None] * len(tasks)
    if not tasks:
        return results, errors, True
    lock = threading.Lock()
    next_index = {"value": 0}
    index_lock = threading.Lock()
    stop_requested = boundary.stop.stop_requested
    worker_count = max(1, min(int(max_workers), len(tasks)))

    def take_next() -> Optional[int]:
        with index_lock:
            index = next_index["value"]
            if index >= len(tasks):
                return None
            next_index["value"] += 1
            return index

    def worker() -> None:
        while True:
            if stop_requested():
                return
            index = take_next()
            if index is None:
                return
            if stop_requested():
                return
            try:
                results[index] = tasks[index]()
            except BaseException as error:  # noqa: BLE001 - reported to caller
                errors[index] = error

    threads = [
        threading.Thread(target=worker, name=f"ultra-task-{number}", daemon=True)
        for number in range(worker_count)
    ]
    for thread in threads:
        thread.start()
    reaped = False
    timeout = (
        boundary.stop_join_seconds if join_timeout is None else float(join_timeout)
    )
    deadline: Optional[float] = None
    while any(thread.is_alive() for thread in threads):
        boundary._poll_gate()
        if boundary.stop.stop_requested() and not reaped:
            reaped = True
            try:
                reap_children()
            except Exception:
                pass
            deadline = time.monotonic() + max(0.0, timeout)
        if deadline is not None:
            if all(not thread.is_alive() for thread in threads):
                break
            if time.monotonic() >= deadline:
                break
        time.sleep(0.005)
    all_stopped = all(not thread.is_alive() for thread in threads)
    return results, errors, all_stopped


# ---------------------------------------------------------------------------
# Staging one group concurrently
# ---------------------------------------------------------------------------

def _unfinished_outcome(
    attempt: ultra_staging.StageAttempt,
    reason: str,
    *,
    clip_results: Sequence[ultra_staging.ClipHealResult] = (),
    unit_results: Sequence[ultra_staging.UnitResult] = (),
    records: Optional[Sequence[NoteRecord]] = None,
    messages: Optional[Sequence[str]] = None,
    hardware_failures: Sequence[object] = (),
    encode_intervals: Sequence[object] = (),
    machine_fault: bool = False,
    cleanup: bool = True,
):
    if cleanup and attempt.cleanup_on_failure:
        try:
            attempt.scratch.cleanup()
        except Exception:
            pass
    # Reuse the same ordering helpers as the serial staging route.
    all_records = (
        tuple(records)
        if records is not None
        else ultra_staging._all_records_for(clip_results, unit_results)
    )
    all_messages = (
        tuple(messages)
        if messages is not None
        else ultra_staging._all_messages_for(clip_results, unit_results)
    )
    return ultra_staging.StageAttemptOutcome(
        person=attempt.person,
        attempt=attempt.attempt,
        result=PersonResult.failed(
            attempt.person, reason, machine_fault=machine_fault
        ),
        staged=None,
        clip_results=tuple(
            sorted(clip_results, key=lambda item: item.ordinal)
        ),
        unit_results=tuple(
            sorted(unit_results, key=lambda item: item.sealed.sealed_index)
        ),
        records=all_records,
        messages=all_messages,
        day_look=None,
        hardware_failures=tuple(hardware_failures),
        encode_intervals=tuple(encode_intervals),
        target=attempt.target,
        scratch=attempt.scratch,
        clip_paths=attempt.clip_paths,
        folders=attempt.folders,
    )


def _select_target_for_box(
    boundary: UltraRunBoundary, box, group_key: str = ""
) -> Optional[Tuple[str, object]]:
    return boundary.assign_target_for_box(group_key, box)


def _update_attempt_target(
    attempt: ultra_staging.StageAttempt,
    boundary: UltraRunBoundary,
    target: object,
) -> None:
    attempt.target = target
    key = boundary.target_key_for_hardware_target(target)
    for context in attempt.contexts:
        worker = context.worker
        worker._hardware_target = target
        worker._resource_target_key = key


def _needs_picture_encode(
    sealed: Sequence[ultra_staging.SealedUnit], box
) -> bool:
    if not sealed:
        return False
    if len(sealed) > 1:
        # Every multi-Unit Fixed Copy re-encodes its picture into the Day Box.
        return True
    unit = sealed[0].unit
    facts = unit.facts
    shape = getattr(facts, "shape", None) if facts is not None else None
    if shape is not None and getattr(shape, "matches", None) is not None:
        try:
            if shape.matches(box):
                return False
        except Exception:
            pass
    return True


def plan_ultra_group(
    engine: DayCleanup,
    person: str,
    clip_paths: Sequence[str],
    folders: Sequence[str],
    *,
    boundary: UltraRunBoundary,
    attempt_number: int = 1,
    target_key: Optional[str] = None,
):
    """Freeze one group, create its owned scratch and seal its Clip contexts."""
    targets = sorted(boundary.snapshot.targets)
    if not targets:
        raise ultra_staging.StagingRefused(
            "no approved hardware target is available for ultra-parallel staging"
        )
    forced_key = str(target_key) if target_key else None
    if forced_key is not None:
        placeholder = boundary.target_for_key(forced_key)
        if placeholder is None:
            raise ultra_staging.StagingRefused(
                "the replacement hardware target is not approved for this run"
            )
    else:
        placeholder_key = targets[0]
        placeholder = boundary.snapshot.targets[placeholder_key].target
    attempt = ultra_staging.plan_stage_attempt(
        engine,
        person,
        clip_paths,
        folders,
        attempt=attempt_number,
        target=placeholder,
        cancel_requested=boundary.stop.stop_requested,
    )
    _update_attempt_target(attempt, boundary, placeholder)
    return attempt


def run_ultra_group(
    engine: DayCleanup,
    person: str,
    clip_paths: Sequence[str],
    folders: Sequence[str],
    *,
    boundary: UltraRunBoundary,
    attempt_number: int = 1,
    reap_children: Optional[Callable[[], None]] = None,
    target_key: Optional[str] = None,
    destination_check: Optional[Callable] = None,
    repair_reserve_hook: Optional[Callable] = None,
    stage_hook: Optional[Callable] = None,
) -> Tuple[ultra_staging.StageAttemptOutcome, ultra_staging.StageAttempt]:
    """Stage one group with concurrent same-target Clips under the ledger."""
    attempt = plan_ultra_group(
        engine,
        person,
        clip_paths,
        folders,
        boundary=boundary,
        attempt_number=attempt_number,
        target_key=target_key,
    )
    return run_planned_ultra_group(
        engine,
        attempt,
        boundary=boundary,
        reap_children=reap_children,
        target_key=target_key,
        destination_check=destination_check,
        repair_reserve_hook=repair_reserve_hook,
        stage_hook=stage_hook,
    )


def _notify_stage_hook(
    stage_hook: Optional[Callable], stage: str, detail: object = None
) -> None:
    if stage_hook is None:
        return
    try:
        stage_hook(stage, detail)
    except Exception:
        pass


def run_planned_ultra_group(
    engine: DayCleanup,
    attempt: ultra_staging.StageAttempt,
    *,
    boundary: UltraRunBoundary,
    reap_children: Optional[Callable[[], None]] = None,
    target_key: Optional[str] = None,
    destination_check: Optional[Callable] = None,
    repair_reserve_hook: Optional[Callable] = None,
    stage_hook: Optional[Callable] = None,
) -> Tuple[ultra_staging.StageAttemptOutcome, ultra_staging.StageAttempt]:
    """Run one already-planned group attempt under the shared ledger."""
    person = attempt.person
    forced_key = str(target_key) if target_key else None
    selected = None
    if reap_children is None:
        supervisor = getattr(engine, "_process_supervisor", None)
        shutdown = getattr(supervisor, "shutdown_and_confirm", None)

        def reap_children():
            if shutdown is not None:
                shutdown()

    max_workers = max(
        1, min(len(attempt.contexts) or 1, boundary.max_production_children)
    )
    _notify_stage_hook(stage_hook, "surveyed", None)

    clip_results: List[ultra_staging.ClipHealResult] = []
    unit_results: List[ultra_staging.UnitResult] = []
    try:
        survey_tasks = [
            (lambda context=context: ultra_staging.survey_clip(context))
            for context in attempt.contexts
        ]
        surveys, survey_errors, survey_stopped = _run_tasks_bounded(
            survey_tasks,
            max_workers=max_workers,
            boundary=boundary,
            reap_children=reap_children,
        )
        if boundary.stop.stop_requested():
            cleanup = survey_stopped
            return (
                _unfinished_outcome(
                    attempt,
                    boundary.stop.reason() or "the cleanup stopped",
                    machine_fault=True,
                    cleanup=cleanup,
                ),
                attempt,
            )
        for error in survey_errors:
            if error is not None:
                raise error
        ordered_surveys = sorted(
            [item for item in surveys if isinstance(item, ultra_staging.ClipSurveyResult)],
            key=lambda item: item.ordinal,
        )
        if len(ordered_surveys) != len(attempt.contexts):
            raise RuntimeError("a Clip survey did not return its result")
        choice = ultra_staging.choose_day_box(ordered_surveys)

        if forced_key is not None:
            forced_target = boundary.target_for_key(forced_key)
            if forced_target is None or not hw.target_box_matches(
                forced_target, choice.box
            ):
                return (
                    _unfinished_outcome(
                        attempt,
                        "the replacement target does not cover the day's "
                        f"{choice.box.width}x{choice.box.height} Day Box, so "
                        "the group was held and every Original stays where it lies",
                        machine_fault=True,
                    ),
                    attempt,
                )
            selected = (forced_key, forced_target)
            boundary.set_target_assignment(person, forced_key)
            _update_attempt_target(attempt, boundary, forced_target)
        else:
            selected = _select_target_for_box(boundary, choice.box, person)
            if selected is not None:
                _key, chosen_target = selected
                _update_attempt_target(attempt, boundary, chosen_target)

        if repair_reserve_hook is not None:
            raw_surveys = [
                item.survey for item in ordered_surveys if item.survey is not None
            ]
            reserve_bytes = 0
            for entry in raw_surveys:
                if not getattr(entry, "damaged", False):
                    continue
                try:
                    size = engine._size_of(entry.path)
                except Exception:
                    size = None
                if size:
                    reserve_bytes += int(size)
            if reserve_bytes:
                problem = repair_reserve_hook(
                    person, raw_surveys, reserve_bytes
                )
                if problem:
                    records = ultra_staging._unique_records(
                        *(item.records for item in ordered_surveys)
                    )
                    messages = ultra_staging._unique_messages(
                        *(item.messages for item in ordered_surveys)
                    )
                    return (
                        _unfinished_outcome(
                            attempt,
                            problem,
                            records=records,
                            messages=messages,
                            machine_fault=True,
                        ),
                        attempt,
                    )

        heal_tasks = [
            (
                lambda context=context, survey=survey: ultra_staging.heal_clip(
                    context, survey, ordered_surveys, choice
                )
            )
            for context, survey in zip(attempt.contexts, ordered_surveys)
        ]
        healed_results, heal_errors, heal_stopped = _run_tasks_bounded(
            heal_tasks,
            max_workers=max_workers,
            boundary=boundary,
            reap_children=reap_children,
        )
        if boundary.stop.stop_requested():
            return (
                _unfinished_outcome(
                    attempt,
                    boundary.stop.reason() or "the cleanup stopped",
                    machine_fault=True,
                    cleanup=heal_stopped,
                ),
                attempt,
            )
        for error in heal_errors:
            if error is not None:
                raise error
        clip_results = sorted(
            [item for item in healed_results if isinstance(item, ultra_staging.ClipHealResult)],
            key=lambda item: item.ordinal,
        )
        if len(clip_results) != len(attempt.contexts):
            raise RuntimeError("a Clip healing step did not return its result")

        sealed = ultra_staging.seal_units(clip_results)
        needs_encode = _needs_picture_encode(sealed, choice.box)
        if not needs_encode:
            # Copy-only and settled groups do not need an encoder slot after
            # their survey/healing is done, so free the latch reservation.
            boundary.release_target_assignment(person)
        _notify_stage_hook(stage_hook, "sealed", (len(sealed), bool(needs_encode)))

        if sealed and destination_check is not None:
            actual_final = ultra_staging.final_path_for_units(
                attempt.scratch.day_folder, person, sealed
            )
            destination_problem = destination_check(
                person, sealed, actual_final
            )
            if destination_problem:
                records = ultra_staging._all_records_for(clip_results)
                messages = ultra_staging._all_messages_for(clip_results)
                return (
                    _unfinished_outcome(
                        attempt,
                        destination_problem,
                        clip_results=clip_results,
                        records=records,
                        messages=messages,
                    ),
                    attempt,
                )

        if needs_encode and selected is None:
            keyless_reason = (
                "no approved picture-writing recipe covers the day's "
                f"{choice.box.width}x{choice.box.height} Day Box, so the "
                "group was held and every Original stays where it lies"
            )
            records = ultra_staging._all_records_for(clip_results)
            messages = ultra_staging._all_messages_for(clip_results)
            return (
                _unfinished_outcome(
                    attempt,
                    keyless_reason,
                    clip_results=clip_results,
                    records=records,
                    messages=messages,
                    machine_fault=True,
                ),
                attempt,
            )
        if selected is not None:
            _key, chosen_target = selected
            _update_attempt_target(attempt, boundary, chosen_target)

        if len(sealed) > 1:
            final_path = ultra_staging.final_path_for_units(
                attempt.scratch.day_folder, person, sealed
            )
            worker_count = max(
                1,
                min(len(sealed), boundary.max_production_children),
            )
            copy_tasks = [
                (
                    lambda unit=unit: ultra_staging.copy_unit(
                        attempt, unit, choice, final_path=final_path
                    )
                )
                for unit in sealed
            ]
            copied, copy_errors, copy_stopped = _run_tasks_bounded(
                copy_tasks,
                max_workers=worker_count,
                boundary=boundary,
                reap_children=reap_children,
            )
            if boundary.stop.stop_requested():
                return (
                    _unfinished_outcome(
                        attempt,
                        boundary.stop.reason() or "the cleanup stopped",
                        clip_results=clip_results,
                        machine_fault=True,
                        cleanup=copy_stopped,
                    ),
                    attempt,
                )
            for error in copy_errors:
                if error is not None:
                    raise error
            unit_results = sorted(
                [item for item in copied if isinstance(item, ultra_staging.UnitResult)],
                key=lambda item: item.sealed.sealed_index,
            )
            if len(unit_results) != len(sealed):
                raise RuntimeError("a Unit copy did not return its result")
            _notify_stage_hook(stage_hook, "assembling", False)
            outcome = ultra_staging.assemble_staged_group(
                attempt, clip_results, choice, unit_results
            )
            return outcome, attempt
        _notify_stage_hook(stage_hook, "assembling", bool(needs_encode))
        outcome = ultra_staging.assemble_staged_group(
            attempt, clip_results, choice, ()
        )
        return outcome, attempt
    except (HandoffStopRequested,) as stop_error:
        cleanup = True
        return (
            _unfinished_outcome(
                attempt,
                str(stop_error)
                or boundary.stop.reason()
                or "the cleanup stopped",
                clip_results=clip_results,
                unit_results=unit_results,
                machine_fault=True,
                cleanup=cleanup,
            ),
            attempt,
        )
    except BaseException as error:
        if isinstance(error, (KeyboardInterrupt, SystemExit)):
            raise
        records = ultra_staging._all_records_for(clip_results, unit_results)
        records = ultra_staging._unique_records(
            records, ultra_staging._records_from_contexts(attempt)
        )
        messages = ultra_staging._all_messages_for(clip_results, unit_results)
        failures, intervals = ultra_staging._all_hardware_for(
            clip_results, unit_results
        )
        reason = str(error) or type(error).__name__
        return (
            _unfinished_outcome(
                attempt,
                reason,
                clip_results=clip_results,
                unit_results=unit_results,
                records=records,
                messages=messages,
                hardware_failures=failures,
                encode_intervals=intervals,
                machine_fault=isinstance(
                    error,
                    (
                        cleanup_engine.ClipUnreadable,
                        cleanup_engine.MachineToolFault,
                        cleanup_engine.RepairUnavailable,
                        cleanup_engine.PictureRescueFailed,
                        cleanup_engine.IndexRebuildToolGone,
                    ),
                ),
            ),
            attempt,
        )

# ---------------------------------------------------------------------------
# Guarded publisher handoff
# ---------------------------------------------------------------------------

def _refuse(
    engine: DayCleanup,
    attempt: ultra_staging.StageAttempt,
    staged: ultra_staging.StagedGroup,
    reason: str,
    outcome: ultra_staging.StageAttemptOutcome,
    *,
    keep_staged: bool = False,
) -> PersonResult:
    person = attempt.person
    _apply_records(engine, outcome.records)
    _apply_messages(engine, outcome.messages)
    if not keep_staged:
        try:
            attempt.scratch.cleanup()
        except Exception:
            pass
    note_path = engine._relative(staged.final_path)
    if engine._note is not None:
        engine._note.append_once(
            NoteRecord(NOTE_SKIPPED, path=note_path, detail=reason)
        )
    logger.error(f"{person}: {reason}")
    return PersonResult.failed(person, reason, machine_fault=True)


def publish_ultra_outcome(
    engine: DayCleanup,
    attempt: ultra_staging.StageAttempt,
    outcome: ultra_staging.StageAttemptOutcome,
) -> PersonResult:
    """Hand one staged group to the existing guarded promotion publisher."""
    person = attempt.person
    staged = outcome.staged
    if staged is None:
        return PersonResult.failed(
            person, "the staged group left no artifact to publish", machine_fault=True
        )
    try:
        scope = recording_exclusion.acquire_finish_scope(
            engine._day_folder,
            person,
            attempt.freeze.bindings,
            extra_folders=attempt.freeze.folders,
        )
    except recording_exclusion.RecordingExclusionUnavailable as error:
        return _refuse(
            engine, attempt, staged, _recording_hold_reason(error), outcome
        )
    previous_scope = getattr(engine, "_active_recording_exclusion", None)
    engine._active_recording_exclusion = scope
    try:
        return _publish_under_exclusion(engine, attempt, staged, outcome)
    finally:
        engine._active_recording_exclusion = previous_scope
        scope.release()


def _proof_relative(engine: DayCleanup, path: str) -> str:
    return os.path.relpath(
        os.path.abspath(str(path)), os.path.abspath(engine._day_folder)
    ).replace(os.sep, "/")


def _proof_box_facts(box):
    if box is None:
        return None
    return [int(box.width), int(box.height)]


def _proof_sound_state(facts) -> str:
    if getattr(facts, "sound_decode_failed", False):
        return "broken"
    return "kept" if getattr(facts, "has_usable_sound", True) else "absent"


def _proof_envelope_for_staged(
    engine: DayCleanup, staged: ultra_staging.StagedGroup
) -> dict:
    """Build the guarded promotion's immutable proof envelope from staging."""
    from . import promotion_record

    proof = staged.proof
    if proof.route == "single" and proof.single is not None:
        single = proof.single
        unit = single.sealed.unit
        facts = single.facts
        original = _proof_relative(engine, unit.original)
        sound_state = _proof_sound_state(facts)
        silenced = [
            _proof_relative(engine, path) for path in staged.silenced
        ]
        route = "native" if single.copied_picture else "retimed"
        return {
            "rule_version": promotion_record.PROOF_RULE_VERSION,
            "route": "FIXED",
            "clip_order": [original],
            "unit_order": [
                {
                    "index": 0,
                    "original": original,
                    "kind": "piece" if getattr(unit, "piece", False) else "clip",
                    "pictures": int(getattr(facts, "picture_count", 0)),
                    "native_pictures": int(getattr(facts, "frame_count", 0)),
                    "timing_seconds": float(getattr(facts, "seconds", 0.0)),
                    "converted_count_proved": bool(
                        getattr(facts, "converted_count_proved", False)
                    ),
                    "sound": sound_state,
                }
            ],
            "pieces": [
                {
                    "pictures": int(getattr(facts, "picture_count", 0)),
                    "passed": True,
                }
            ],
            "observed_sources": [
                {
                    "relative_path": original,
                    "pictures": int(getattr(facts, "picture_count", 0)),
                    "native_pictures": int(getattr(facts, "frame_count", 0)),
                    "converted_count_proved": bool(
                        getattr(facts, "converted_count_proved", False)
                    ),
                    "timing_seconds": float(getattr(facts, "seconds", 0.0)),
                    "presented_seconds": (
                        float(facts.presented_seconds)
                        if getattr(facts, "presented_seconds", None) is not None
                        else None
                    ),
                    "sound": sound_state,
                }
            ],
            "admitted_coverage": {
                "native_count": int(getattr(facts, "frame_count", 0)),
                "converted_count": (
                    int(facts.converted_frames)
                    if getattr(facts, "converted_frames", None) is not None
                    else None
                ),
                "converted_count_proved": bool(
                    getattr(facts, "converted_count_proved", False)
                ),
                "coverage_seconds": float(getattr(facts, "seconds", 0.0)),
            },
            "picture_timing": {
                "copied": bool(single.copied_picture),
                "day_box": _proof_box_facts(proof.day_box),
            },
            "sound_end_facts": {
                "silenced": silenced,
                "has_usable_sound": bool(
                    getattr(facts, "has_usable_sound", True)
                ),
                "sound": sound_state,
            },
            "exact_checks": {
                "required": bool(single.exact_required),
                "route": route if single.exact_required else "",
            },
            "day_box": _proof_box_facts(proof.day_box),
            "join_partition": [[0]],
            "groups_joined": 1,
            "accounting": engine._proof_accounting_dict(single.accounting),
        }
    if proof.route == "joined" and proof.multi is not None:
        multi = proof.multi
        units = tuple(multi.healed.units)
        measurements = tuple(multi.measurements)
        artifact_index = {}
        for index, result in enumerate(staged.unit_results):
            key = os.path.abspath(str(result.artifact_path))
            artifact_index[key] = index
        raw_partition = []
        for group in multi.partition.leaf_groups:
            indexes = []
            for path in group:
                key = os.path.abspath(str(path))
                if key not in artifact_index:
                    raise promotion_record.PromotionRecordError(
                        "the staged join partition names a copy that is not "
                        "one of the sealed Units, so nothing was published"
                    )
                indexes.append(artifact_index[key])
            raw_partition.append(indexes)
        flattened = [value for group in raw_partition for value in group]
        if (
            len(raw_partition) != multi.partition.groups_joined
            or any(not group for group in raw_partition)
            or flattened != list(range(len(measurements)))
        ):
            raise promotion_record.PromotionRecordError(
                "the staged join partition does not cover the sealed Units in "
                "order, so nothing was published"
            )
        if multi.partition.nested and (
            not multi.partition.group_files
            or len(multi.partition.group_files) != len(raw_partition)
            or tuple(multi.partition.final_inputs)
            != tuple(multi.partition.group_files)
        ):
            raise promotion_record.PromotionRecordError(
                "the nested staged join history does not match its ordered "
                "copy partition, so nothing was published"
            )
        unit_order = []
        observed = []
        for index, (measure, unit) in enumerate(zip(measurements, units)):
            original = _proof_relative(engine, unit.original)
            copy = getattr(measure, "copy", None)
            sound = str(getattr(copy, "sound", "kept"))
            timing = float(getattr(copy, "recording_seconds", 0.0))
            pictures = int(getattr(measure, "pictures", 0))
            facts = getattr(unit, "facts", None)
            native_pictures = int(getattr(facts, "frame_count", 0))
            source_pictures = int(getattr(facts, "picture_count", pictures))
            unit_order.append(
                {
                    "index": index,
                    "original": original,
                    "kind": "piece" if getattr(unit, "piece", False) else "clip",
                    "pictures": pictures,
                    "native_pictures": native_pictures,
                    "timing_seconds": timing,
                    "sound": sound,
                }
            )
            observed.append(
                {
                    "relative_path": original,
                    "pictures": pictures,
                    "source_pictures": source_pictures,
                    "source_native_pictures": native_pictures,
                    "timing_seconds": timing,
                    "sound": sound,
                }
            )
        kept_seconds = sum(
            float(getattr(measure, "picture_seconds", 0.0))
            for measure in measurements
        )
        missing_seconds = sum(
            float(getattr(clip, "missing_seconds", 0.0) or 0.0)
            for clip in multi.healed.clips
        )
        silenced = [
            _proof_relative(engine, path) for path in multi.silenced
        ]
        return {
            "rule_version": promotion_record.PROOF_RULE_VERSION,
            "route": "MERGED",
            "clip_order": [item["relative_path"] for item in observed],
            "unit_order": unit_order,
            "pieces": [
                {"pictures": int(getattr(measure, "pictures", 0)), "passed": True}
                for measure in measurements
            ],
            "observed_sources": observed,
            "admitted_coverage": {
                "units": [
                    {
                        "relative_path": item["relative_path"],
                        "native_count": item["source_native_pictures"],
                        "converted_count": item["source_pictures"],
                        "coverage_seconds": item["timing_seconds"],
                    }
                    for item in observed
                ],
                "accounting": {
                    "recorded_seconds": kept_seconds + missing_seconds,
                    "kept_seconds": kept_seconds,
                    "missing_seconds": missing_seconds,
                    "dead_tail_seconds": 0.0,
                    "sound_only_seconds": 0.0,
                    "source_time_problem": "",
                    "rounding_slack_seconds": "0",
                },
            },
            "picture_timing": {
                "day_box": _proof_box_facts(proof.day_box),
                "units": [
                    {
                        "pictures": item["pictures"],
                        "timing_seconds": item["timing_seconds"],
                    }
                    for item in unit_order
                ],
            },
            "sound_end_facts": {
                "silenced": silenced,
                "sounds": [item["sound"] for item in observed],
            },
            "exact_checks": {
                "required": bool(multi.exact_required),
                "route": "",
            },
            "day_box": _proof_box_facts(proof.day_box),
            "join_partition": raw_partition,
            "groups_joined": len(raw_partition),
            "accounting": {
                "recorded_seconds": kept_seconds + missing_seconds,
                "kept_seconds": kept_seconds,
                "missing_seconds": missing_seconds,
                "dead_tail_seconds": 0.0,
                "sound_only_seconds": 0.0,
                "source_time_problem": "",
                "rounding_slack_seconds": "0",
            },
        }
    raise promotion_record.PromotionRecordError(
        "the staged group proof names no usable route for a promotion envelope"
    )


def _publish_under_exclusion(
    engine: DayCleanup,
    attempt: ultra_staging.StageAttempt,
    staged: ultra_staging.StagedGroup,
    outcome: ultra_staging.StageAttemptOutcome,
) -> PersonResult:
    person = attempt.person
    filed = ultra_staging.staged_membership_problem(
        attempt.freeze, staged.staged_path, scratch=attempt.scratch
    )
    if filed:
        return _refuse(engine, attempt, staged, filed, outcome)

    frozen = attempt.freeze.by_relative()
    authorized: List[promotion_record.OriginalBinding] = []
    seen = set()
    for path in staged.authorized_originals:
        relative = os.path.relpath(
            os.path.abspath(path), os.path.abspath(engine._day_folder)
        ).replace(os.sep, "/")
        binding = promotion_record.match_frozen_binding(
            attempt.freeze.bindings,
            engine._day_folder,
            relative,
            os.path.abspath(path),
        )
        if binding is None:
            return _refuse(
                engine,
                attempt,
                staged,
                "an Original the worker admitted for disposal was not part of "
                "the frozen group set, so nothing was published",
                outcome,
            )
        key = binding.relative_path
        if key in seen:
            continue
        seen.add(key)
        authorized.append(binding)
    preserved = [
        binding for key, binding in frozen.items() if key not in seen
    ]
    for path in staged.authorized_originals:
        engine._capture_disposition_identity(path)

    def prove_final(final_path: str, _record) -> Optional[str]:
        return staged.prove_final_name(final_path, engine)

    def record_outcome(record) -> None:
        _apply_records(engine, outcome.records)
        engine._note_healing(staged.healed)
        engine._note.append(
            NoteRecord(
                record.record_kind,
                path=record.destination,
                detail=record.record_detail,
            )
        )
        for kind, path, detail in record.auxiliary_records:
            engine._note.append_once(
                NoteRecord(kind=kind, path=path, detail=detail)
            )
        engine._say_the_day_is_written(person, staged.healed)

    def recycle(path: str) -> None:
        engine._recycle_promoted_original(path)

    def dispose_folder(_person: str, folder: str) -> None:
        promoted = PromotedDay(
            person=person,
            person_folder=folder,
            day_file=staged.final_path,
            missing_seconds=staged.healed.missing_seconds,
            folders=attempt.folders or (folder,),
        )
        engine._dispose_person_folder(promoted)

    publisher = promotion_record.PromotionPublisher(
        engine._day_folder,
        guard=engine._guard_mutation,
        scope=getattr(engine, "_active_recording_exclusion", None),
        prove_final=prove_final,
        record_outcome=record_outcome,
        recycle=recycle,
        dispose_folder=dispose_folder,
        check_guards=engine._promotion_guard_problem,
    )
    source_folders = tuple(attempt.freeze.folders or ())
    closeout_folders = tuple(
        dict.fromkeys(
            list(attempt.freeze.folders or ())
            + [staged.folder, os.path.dirname(staged.final_path)]
        )
    )
    try:
        proof_envelope = _proof_envelope_for_staged(engine, staged)
    except promotion_record.PromotionRecordError as error:
        return _refuse(
            engine,
            attempt,
            staged,
            f"the staged join history could not be bound as durable proof "
            f"({error}), so nothing was published and every Original stays "
            "where it lies",
            outcome,
        )
    publication = publisher.publish(
        person=person,
        staged_path=staged.staged_path,
        final_path=staged.final_path,
        originals=tuple(authorized),
        preserved_originals=tuple(preserved),
        record_kind=staged.record_kind,
        record_detail=staged.record_detail,
        auxiliary_records=staged.auxiliary_records,
        group_name=person,
        source_folders=source_folders,
        closeout_folders=closeout_folders,
        proof=proof_envelope,
    )
    if publication.status == "published":
        _apply_messages(engine, outcome.messages)
        _apply_day_look(engine, person, outcome.day_look)
        if publication.disposal_pending:
            detail = publication.reason or (
                "an authorized Original was not recycled"
            )
            message = (
                f"{person}: the day file is published; disposal pending "
                f"({detail})"
            )
            logger.warning(message)
            engine._run_messages.append(message)
            if engine._note is not None:
                engine._note.append_once(
                    NoteRecord(
                        NOTE_SKIPPED,
                        path=publication.record.destination
                        if publication.record is not None
                        else os.path.basename(staged.final_path),
                        detail=f"published; disposal pending: {detail}",
                    )
                )
        try:
            attempt.scratch.cleanup()
        except Exception:
            pass
        return PersonResult(person=person, handled=True)

    reason = publication.reason or (
        "the ultra-parallel publication was refused, so the group was left "
        "unfinished"
    )
    retained = _record_still_in_ledger(
        engine._day_folder,
        publication.record.token if publication.record is not None else None,
    )
    return _refuse(
        engine,
        attempt,
        staged,
        reason,
        outcome,
        keep_staged=retained,
    )


# ---------------------------------------------------------------------------
# Day-wide coordinator: bounded admission and as-ready publishing
# ---------------------------------------------------------------------------


@dataclass
class _UltraDiskReservation:
    """Future-growth reservation for one admitted group, keyed by its scratch."""

    group_index: int
    scratch_root: str
    day_volume: str
    base_peak: int
    repair_reserve: int = 0

    def written_bytes(self) -> int:
        root = self.scratch_root
        if not root or not os.path.isdir(root):
            return 0
        total = 0
        try:
            for current, _dirs, names in os.walk(root):
                for name in names:
                    try:
                        total += int(os.path.getsize(os.path.join(current, name)))
                    except OSError:
                        pass
        except OSError:
            pass
        return total

    def future_growth(self, volume: str, day_folder: str) -> int:
        if str(volume) != self.day_volume:
            return 0
        return max(
            0,
            int(self.base_peak)
            + int(self.repair_reserve)
            - self.written_bytes(),
        )

    def note_dirs(self) -> List[str]:
        return []


class UltraDayProcessor:
    """Admit a bounded day-wide window and publish each group as it is ready."""

    def __init__(self, boundary: UltraRunBoundary) -> None:
        self.boundary = boundary

    def run_day(
        self,
        engine: DayCleanup,
        layout,
        left: List[PersonResult],
    ) -> DayResult:
        if not self.boundary.stop.stop_requested():
            _sweep_stale_ultra_scratch(engine)
        return _UltraCoordinator(engine, layout, left, self.boundary).run()


def _sweep_stale_ultra_scratch(engine: DayCleanup) -> None:
    """Remove unreferenced owned ultra scratch left by an earlier run.

    Recovery has already run under the gate's initial settling interval.  Only
    a top-level folder carrying a matching owner marker is considered, and any
    root that a surviving durable promotion record names is preserved for
    recovery/held proof instead of being guessed away.
    """
    folder = os.path.abspath(engine._day_folder)
    try:
        owned = {
            str(item).replace("\\", "/").casefold().rstrip("/")
            for item in promotion_record.ledger_owned_paths(folder)
        }
    except Exception:
        return
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return
    for entry in entries:
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        if not ultra_staging.is_owned_scratch_root(folder, entry.path):
            continue
        relative = os.path.relpath(entry.path, folder).replace(os.sep, "/").casefold()
        if any(
            item == relative or item.startswith(relative + "/")
            for item in owned
        ):
            continue
        try:
            ultra_staging._remove_path(entry.path)
        except Exception as error:
            logger.warning(
                "Stale ultra-parallel scratch could not be removed safely: "
                f"{error}"
            )


class _UltraCoordinator(hardware_parallel.HardwareCoordinator):
    """Own day-wide admission, dispatch metadata, ready order and publisher."""

    def __init__(
        self,
        engine: DayCleanup,
        layout,
        left: List[PersonResult],
        boundary: UltraRunBoundary,
    ) -> None:
        self.boundary = boundary
        super().__init__(engine, layout, left)
        targets = tuple(
            boundary.snapshot.targets[key].target
            for key in sorted(boundary.snapshot.targets)
        )
        self.targets = targets
        self.adapter_order = {}
        for target in targets:
            self.adapter_order.setdefault(
                target.adapter.identity, len(self.adapter_order)
            )
        self._reaped = False
        self._ready_seq = 0
        self._publisher_queue = collections.deque()
        self._publisher_closed = False
        self._publisher_thread = None
        self._publisher_stop_reason = ""
        self._terminal_result: Optional[DayResult] = None
        self._gate_closed = False
        for group in self.groups.values():
            group._ultra_pre_checked = False
            group._ultra_pre_failed = None
            group._ultra_plan = None
            group._ultra_attempt = None
            group._ultra_stage_done = False
            group._ultra_queued_pre = False
            group._ultra_published = False
            group._ultra_released = False
            group._ultra_active = False
            group._ultra_started = False
            group._ultra_gate_started = False
            group._ultra_ready_seq = None
            group._ultra_error = ""
            group._ultra_thread = None
            group._ultra_folder_keys = frozenset()
            group._ultra_identity_keys = frozenset()
            group._ultra_space_deferred = False
        boundary.gate_poll = self._gate_poll

    def _run_recorded(self, plan):
        if not getattr(self.engine, "merge_leftovers", False):
            return super()._run_recorded(plan)
        engine = self.engine
        person = plan.group.person
        previous_person = getattr(engine, "_attempt_person", "")
        previous_meta = getattr(engine, "_ultra_grant_meta", None)
        engine._attempt_person = person
        engine._ultra_grant_meta = {
            "stage": "finish",
            "priority": "finish",
            "subtype": "join",
            "order": (10 ** 6, 0, 3),
            "task": "merge",
        }
        pending = [
            clip.path
            for clip in plan.group.clips
            if not engine._is_handled(clip.path)
        ]
        try:
            return super()._run_recorded(plan)
        except clip_normalizer.HardwareBindingRefused as error:
            engine._note_attempts(person, pending)
            reason = (
                "hardware-only video encoding was refused before the merged "
                f"day could be built: {error}"
            )
            logger.error(f"{person}: {reason}")
            result = PersonResult.failed(person, reason, machine_fault=True)
            self.left.append(result)
            engine._record_group_outcome(person, "unfinished", reason)
            return None
        except UltraRecipeRefused as error:
            engine._note_attempts(person, pending)
            reason = (
                "the approved ultra-parallel recipe was refused before the "
                f"merged day could be built: {error}"
            )
            logger.error(f"{person}: {reason}")
            result = PersonResult.failed(person, reason, machine_fault=True)
            self.left.append(result)
            engine._record_group_outcome(person, "unfinished", reason)
            return None
        finally:
            engine._attempt_person = previous_person
            engine._ultra_grant_meta = previous_meta
            self.boundary.release_target_assignment(person)

    def _gate_admit_or_wait(self) -> bool:
        """Admit one new group, letting a closed gate resume only after a
        fresh uninterrupted light settling stretch once the cohort drained."""
        if self._gate_try_admit():
            return True
        if self.boundary.stop_requested or self.stop_requested():
            return False
        gate = self.gate
        before = getattr(gate, "before_person", None) if gate is not None else None
        if before is None:
            return bool(self._gate_try_admit())
        self._gate_poll()
        try:
            if not bool(before("")):
                return False
        except Exception:
            return False
        return bool(self._gate_try_admit())

    @staticmethod
    def _brief_reason(text: object, limit: int = 260) -> str:
        collapsed = " ".join(str(text or "").split())
        if len(collapsed) <= limit:
            return collapsed
        return collapsed[:limit].rstrip() + " ..."

    def _available_replacement_keys(self, failed_target):
        recipe = getattr(failed_target, "recipe", None)
        if recipe is None:
            return None
        dims = (
            int(getattr(recipe, "box_width", 0) or 0),
            int(getattr(recipe, "box_height", 0) or 0),
        )
        if not dims[0] or not dims[1]:
            return None
        allowed = []
        for key in self.boundary.target_keys():
            alternate = self.boundary.target_for_key(key)
            other = getattr(alternate, "recipe", None)
            if other is None:
                continue
            if (
                int(getattr(other, "box_width", 0) or 0),
                int(getattr(other, "box_height", 0) or 0),
            ) == dims:
                allowed.append(key)
        return allowed

    def _maybe_replace_group(self, person: str, group, attempt, outcome):
        """Return (outcome, attempt) after at most one whole-group replacement."""
        if outcome is None or attempt is None or outcome.result.handled:
            return outcome, attempt
        if self.boundary.stop_requested or self.stop_requested():
            return outcome, attempt
        info = ultra_contention.classify_staged_failure(
            outcome, getattr(outcome.result, "reason", "")
        )
        if info is None or not info.replaceable:
            return outcome, attempt
        failed_target = getattr(outcome, "target", None) or getattr(
            attempt, "target", None
        )
        failed_key = self.boundary.target_key_for_hardware_target(failed_target)
        if failed_key and info.kind != ultra_contention.BUSY:
            self.boundary.report_hardware_failure(failed_key, info)
        failed_words = (
            hw.target_words(failed_target)
            if failed_target is not None
            else str(failed_key or "an approved hardware target")
        )
        detail = self._brief_reason(info.detail)
        # No replacement may start while any previous child of this group still
        # holds a permit or writes its scratch.
        if self.boundary.active_for_group(person) > 0:
            reason = (
                f"{person}: hardware attempt 1 on {failed_words} failed "
                f"({info.kind}): {detail}. A prior child could not be confirmed "
                "exited, so no replacement ran, every Original was kept and the "
                "group was left unfinished."
            )
            annotated = replace(
                outcome,
                result=PersonResult.failed(person, reason, machine_fault=True),
            )
            return annotated, attempt
        available = self._available_replacement_keys(failed_target)
        decision = self.boundary.retry_eligibility(
            info.retry_failure_kind,
            attempt_number=int(getattr(attempt, "attempt", 1) or 1),
            replacement_attempted=int(getattr(attempt, "attempt", 1) or 1) >= 2,
            target_key=failed_key,
            available_target_keys=available,
        )
        if not decision.eligible or not decision.alternate_target_key:
            reason = (
                f"{person}: hardware attempt 1 on {failed_words} failed "
                f"({info.kind}): {detail}. No other permitted approved hardware "
                "target or resource route could complete this group, so no "
                "replacement ran, every Original was kept and the group was left "
                "unfinished."
            )
            annotated = replace(
                outcome,
                result=PersonResult.failed(person, reason, machine_fault=True),
            )
            return annotated, attempt
        alternate_key = str(decision.alternate_target_key)
        alternate_target = self.boundary.target_for_key(alternate_key)
        alternate_words = (
            hw.target_words(alternate_target)
            if alternate_target is not None
            else alternate_key
        )
        # Retire the failed attempt's private scratch before any fresh attempt so
        # no artifact or proof can be spliced into the replacement.
        try:
            outcome.scratch.cleanup()
        except Exception:
            pass
        message = (
            f"{person}: hardware attempt 1 on {failed_words} failed "
            f"({info.kind}): {detail}. One whole-group replacement starts on "
            f"{alternate_words} with fresh scratch and fresh proofs; the earlier "
            "attempt's artifacts were discarded and every Original stays in place."
        )
        logger.warning(message)
        self.engine._run_messages.append(message)
        try:
            new_outcome, new_attempt = run_ultra_group(
                self.engine,
                person,
                group.clip_paths,
                group.folders,
                boundary=self.boundary,
                attempt_number=2,
                reap_children=self._reap_children,
                target_key=alternate_key,
                destination_check=lambda p, sealed, final: self._reserve_actual_destination(
                    group, p, final
                ),
                repair_reserve_hook=lambda p, survey, reserve: self._reserve_repair_for(
                    group, p, survey, reserve
                ),
                stage_hook=lambda stage, detail: self._stage_hook(
                    group, stage, detail
                ),
            )
        except BaseException as error:
            if isinstance(error, (KeyboardInterrupt, SystemExit)):
                raise
            reason = (
                f"{person}: hardware attempt 1 on {failed_words} failed "
                f"({info.kind}): {detail}. The one whole-group replacement on "
                f"{alternate_words} could not be planned or run safely: "
                f"{self._brief_reason(error)}. Every Original was kept and the "
                "group was left unfinished."
            )
            annotated = replace(
                outcome,
                result=PersonResult.failed(person, reason, machine_fault=True),
            )
            return annotated, attempt
        if new_outcome is not None and new_outcome.result.handled:
            return new_outcome, new_attempt
        second_reason = (
            getattr(new_outcome.result, "reason", "")
            if new_outcome is not None
            else "the replacement worker left no result"
        )
        reason = (
            f"{person}: the group was left unfinished after 2 hardware attempts. "
            f"Attempt 1 on {failed_words} failed ({info.kind}): {detail}. "
            f"Attempt 2 on {alternate_words} failed: "
            f"{self._brief_reason(second_reason)}. Every Original was kept and no "
            "partial group was reported as done."
        )
        if new_outcome is not None:
            annotated = replace(
                new_outcome,
                result=PersonResult.failed(person, reason, machine_fault=True),
            )
            return annotated, new_attempt or attempt
        annotated = replace(
            outcome,
            result=PersonResult.failed(person, reason, machine_fault=True),
        )
        return annotated, attempt


    # -- stop and result helpers -----------------------------------------
    def _reap_children(self) -> None:
        if self._reaped:
            return
        self._reaped = True
        supervisor = getattr(self.engine, "_process_supervisor", None)
        shutdown = getattr(supervisor, "shutdown_and_confirm", None)
        if shutdown is not None:
            try:
                shutdown()
            except Exception:
                pass
        self.boundary.stop.notify()

    def _stop_now(self) -> Optional[Tuple[str, str]]:
        if self.cancel_event.is_set() or self.boundary.stop_requested or self.stop_requested():
            kind = self.boundary.stop_kind()
            reason = self.boundary.stop_reason()
            if not kind:
                if self.engine._handoff_stop_requested():
                    kind = "handoff"
                    reason = reason or (
                        "the cleanup stopped safely for the planned Windows reboot handoff"
                    )
                else:
                    kind = "hard"
                    reason = reason or "the cleanup stopped"
            if not reason:
                reason = (
                    "the cleanup stopped safely for the planned Windows reboot handoff"
                    if kind == "handoff"
                    else "the cleanup stopped"
                )
            return reason, kind
        return None

    def _ensure_boundary_stop(self, reason: str, kind: str) -> None:
        if not self.boundary.stop_requested:
            self.boundary.request_stop(reason, kind=kind)
        else:
            self.boundary.stop.notify()

    def _stop_result(self, reason: str) -> DayResult:
        self._reap_children()
        engine = self.engine
        if self.boundary.stop_kind() == "handoff":
            return engine._stopped_for_handoff(self.layout, self.left)
        clean_reason = reason or "the cleanup stopped"
        try:
            return engine._stopped(
                self.layout,
                reason=clean_reason,
                messages=(clean_reason,),
                problem=clean_reason,
                unfinished=engine._unfinished_lines(self.left),
                always_report=True,
                machine_fault=True,
            )
        except (HandoffStopRequested, cleanup_engine.MutationGuardDenied):
            return DayResult(
                exit_code=cleanup_engine.EXIT_STOPPED,
                summary=None,
                messages=(clean_reason,),
                reason=clean_reason,
            )

    def _check_stop(self) -> Optional[DayResult]:
        stop_now = self._stop_now()
        if stop_now is not None:
            reason, kind = stop_now
            self._ensure_boundary_stop(reason, kind)
            return self._stop_result(reason)
        return None

    def _disk_stop_for(self, person: str, problem: str) -> DayResult:
        engine = self.engine
        try:
            return engine._stopped(
                self.layout,
                reason=f"not enough room for {person}'s day",
                messages=(problem,),
                problem=f"not enough disk room for {person}'s day",
                unfinished=engine._unfinished_lines(self.left),
                machine_fault=True,
            )
        except (HandoffStopRequested, cleanup_engine.MutationGuardDenied):
            return DayResult(
                exit_code=cleanup_engine.EXIT_STOPPED,
                summary=None,
                messages=(problem,),
                reason=f"not enough room for {person}'s day",
            )

    # -- claims and destination checks -----------------------------------
    def _claim_for_planned(self, group, attempt):
        freeze = attempt.freeze
        day_folder = self.engine._day_folder
        existing = group.claim
        original_paths = set(existing.original_paths)
        original_ids = set(existing.original_ids)
        identity_keys = set()
        folders = set(existing.folders)
        for binding in freeze.bindings:
            path = os.path.abspath(
                os.path.join(day_folder, *str(binding.relative_path).split("/"))
            )
            original_paths.add(hardware_parallel._norm(path))
            folders.add(hardware_parallel._norm(os.path.dirname(path)))
            identity = binding.identity or {}
            try:
                dev = int(identity.get("device"))
                ino = int(identity.get("inode"))
            except (TypeError, ValueError):
                continue
            original_ids.add((dev, ino))
            identity_keys.add((dev, ino))
        for folder in freeze.folders:
            folders.add(hardware_parallel._norm(folder))
        folder_keys = set()
        for folder in sorted(folders):
            folder_keys.add(("path", str(folder)))
            try:
                folder_keys.add(
                    ("id", folder_lease.folder_identity(folder).key())
                )
            except Exception:
                pass
        claim = hardware_parallel.GroupClaim(
            person=group.person,
            original_paths=frozenset(original_paths),
            original_ids=frozenset(original_ids),
            folders=tuple(sorted(folders)),
            destination_name=group.plan.planned_name
            or existing.destination_name,
            scratch_key=existing.scratch_key,
        )
        return claim, frozenset(folder_keys), frozenset(identity_keys)

    def _conflicts_with_values(
        self,
        claim,
        folder_keys,
        identity_keys,
        *,
        exclude_index: Optional[int],
    ) -> bool:
        for other in self.groups.values():
            if other.index == exclude_index:
                continue
            if not getattr(other, "claims_held", False):
                continue
            if hardware_parallel.claims_conflict(
                self.engine, claim, other.claim
            ):
                return True
            if folder_keys & getattr(other, "_ultra_folder_keys", frozenset()):
                return True
            if identity_keys & getattr(
                other, "_ultra_identity_keys", frozenset()
            ):
                return True
        return False

    def _top_level_occupant(self, name: str) -> str:
        try:
            with os.scandir(self.engine._day_folder) as entries:
                for entry in entries:
                    if self.engine._same_destination_slot(entry.name, name):
                        return entry.name
        except OSError:
            return ""
        return ""

    def _reserve_actual_destination(
        self, group, person: str, final_path: str
    ) -> Optional[str]:
        final_name = os.path.basename(str(final_path))
        if not final_name:
            return "the group has no usable destination name"
        with self.cond:
            for other in self.groups.values():
                if other is group or not getattr(other, "claims_held", False):
                    continue
                other_name = other.claim.destination_name
                if other_name and self.engine._same_destination_slot(
                    other_name, final_name
                ):
                    return (
                        f'the actual destination "{final_name}" conflicts '
                        f'with {other.person}\'s claimed destination '
                        f'"{other_name}", so the group was held'
                    )
            occupant = self._top_level_occupant(final_name)
            if occupant:
                return (
                    f'the actual destination "{final_name}" is already '
                    f'occupied by "{occupant}", so nothing was overwritten'
                )
            group.claim = replace(
                group.claim, destination_name=final_name
            )
            return None

    def _reserve_repair_for(
        self, group, person: str, survey, reserve_bytes: int
    ) -> Optional[str]:
        with self.cond:
            holder = group.holder
            if holder is None:
                return None
            if self.engine._disk_rule.ignore:
                return None
            holder.repair_reserve += int(reserve_bytes)
            problem = self._disk_problem_existing()
            if problem is not None:
                holder.repair_reserve -= int(reserve_bytes)
            return problem

    # -- stage hook: update pending resource classes ---------------------
    def _stage_hook(self, group, stage: str, detail: object) -> None:
        if stage in ("surveyed", "start"):
            kinds = ("video",)
        elif stage == "sealed":
            try:
                count, needs_encode = detail
            except Exception:
                count, needs_encode = (1, True)
            if int(count) > 1 or (int(count) == 1 and bool(needs_encode)):
                kinds = ("video",)
            else:
                kinds = ()
        elif stage == "assembling":
            needs_video = bool(detail) if isinstance(detail, bool) else False
            kinds = ("video",) if needs_video else ()
        else:
            return
        self.boundary.set_stage_group_pending(group.person, kinds)

    # -- admission -------------------------------------------------------
    def _has_active_groups(self) -> bool:
        return any(
            getattr(group, "_ultra_active", False)
            and not getattr(group, "_ultra_released", False)
            for group in self.groups.values()
        )

    def _enqueue_ready_locked(self, group, outcome) -> None:
        self._ready_seq += 1
        group._ultra_ready_seq = self._ready_seq
        self._publisher_queue.append((group, outcome))
        self.cond.notify_all()

    def _queue_pre_failed(self, group, result: PersonResult) -> None:
        with self.cond:
            group._ultra_pre_failed = result
            group._ultra_active = True
            group._ultra_queued_pre = True
            group._ultra_pre_checked = True
            self._enqueue_ready_locked(group, None)

    def _start_stage_thread(self, group) -> None:
        thread = threading.Thread(
            target=self._stage_group_thread,
            args=(group,),
            name=f"ultra-stage-{group.person}",
            daemon=True,
        )
        group._ultra_thread = thread
        thread.start()

    def _gate_probe_new_group(self, group) -> None:
        """Give a just-started group a brief moment to show gate contention.

        With the gate off there is nothing to observe.  With a live gate a
        group whose first tool turns the facts hostile closes admission before
        the next group enters the cohort, while a light reading lets the
        day-wide window fill as usual.
        """
        gate = self.gate
        if gate is None or getattr(gate, "mode", "") == "off":
            return
        deadline = time.monotonic() + 0.05
        while time.monotonic() < deadline:
            self._gate_poll()
            if self._stop_now() is not None:
                return
            if self._gate_closed:
                return
            if not self._gate_try_admit():
                self._gate_closed = True
                return
            if any(
                grant.group == group.person and not grant.active
                for grant in self.boundary.grants
            ):
                return
            time.sleep(0.002)

    def _admit_available(self) -> Optional[DayResult]:
        engine = self.engine
        for index in sorted(self.groups):
            group = self.groups[index]
            if getattr(group, "_ultra_released", False):
                continue
            if getattr(group, "_ultra_started", False) or getattr(
                group, "_ultra_queued_pre", False
            ):
                continue
            stop_now = self._stop_now()
            if stop_now is not None:
                break
            if not getattr(group, "_ultra_pre_checked", False):
                failed, _pre_kind = self._precheck(
                    group.plan, list(group.pending)
                )
                group._ultra_pre_checked = True
                if failed is not None:
                    self._queue_pre_failed(group, failed)
                    continue
            if self._conflicts_with_values(
                group.claim,
                getattr(group, "_ultra_folder_keys", frozenset()),
                getattr(group, "_ultra_identity_keys", frozenset()),
                exclude_index=index,
            ):
                continue
            if self._gate_closed or not self._gate_try_admit():
                self._gate_closed = True
                if self._has_active_groups():
                    break
                if not self._gate_admit_or_wait():
                    if self._stop_now() is not None:
                        break
                    return engine._stopped_at_gate(self.layout, self.left)
                self._gate_closed = False
            weights = self._candidate_weights(group)
            if weights is None:
                message = (
                    "the real size of the Clips could not be read, so nothing "
                    "was done"
                )
                if self._has_active_groups():
                    group._ultra_space_deferred = True
                    break
                return self._disk_stop_for(group.person, message)
            with self.cond:
                problem = self._disk_problem_for_candidate(group, weights)
            if problem is not None:
                if not group._ultra_space_deferred:
                    group._ultra_space_deferred = True
                    logger.info(
                        f"{group.person}: waiting for another group to "
                        "release reserved disk room before starting."
                    )
                if self._has_active_groups():
                    break
                return self._disk_stop_for(group.person, problem)
            try:
                attempt = plan_ultra_group(
                    engine,
                    group.person,
                    list(group.clip_paths),
                    list(group.folders),
                    boundary=self.boundary,
                    attempt_number=1,
                )
            except Exception as error:
                result = PersonResult.failed(
                    group.person, str(error), machine_fault=True
                )
                self._queue_pre_failed(group, result)
                continue
            claim, folder_keys, identity_keys = self._claim_for_planned(
                group, attempt
            )
            if self._conflicts_with_values(
                claim,
                folder_keys,
                identity_keys,
                exclude_index=index,
            ):
                try:
                    attempt.scratch.cleanup()
                except Exception:
                    pass
                continue
            admission = self.boundary.admit_group(group.person)
            if not admission.admitted:
                try:
                    attempt.scratch.cleanup()
                except Exception:
                    pass
                reason = admission.reason or ""
                if self.boundary.stop_requested:
                    break
                if "window" in reason:
                    break
                if "conflict" in reason or "space" in reason:
                    group._ultra_space_deferred = True
                    break
                self._gate_closed = True
                break
            group._ultra_active = True
            group._ultra_started = True
            group._ultra_plan = attempt
            group.claim = claim
            group._ultra_folder_keys = folder_keys
            group._ultra_identity_keys = identity_keys
            group.claims_held = True
            group.results_before = set(
                engine._recorded_results_for_group(group.person)
            )
            holder = _UltraDiskReservation(
                group_index=index,
                scratch_root=attempt.scratch.root,
                day_volume=self.day_volume,
                base_peak=engine._disk_rule.room_needed(weights),
            )
            group.holder = holder
            self.holders[index] = holder
            self._gate_started(group.person)
            group._ultra_gate_started = True
            self.boundary.set_stage_group_pending(
                group.person, ("video", "non_video")
            )
            self._start_stage_thread(group)
            self._gate_probe_new_group(group)
            if self._stop_now() is not None:
                break
            if self._gate_closed and self._has_active_groups():
                break
        return None

    # -- staging threads -------------------------------------------------
    def _stage_group_thread(self, group) -> None:
        outcome = None
        attempt = group._ultra_plan
        error = ""
        try:
            outcome, attempt = run_planned_ultra_group(
                self.engine,
                group._ultra_plan,
                boundary=self.boundary,
                reap_children=self._reap_children,
                destination_check=lambda person, sealed, final: self._reserve_actual_destination(
                    group, person, final
                ),
                repair_reserve_hook=lambda person, survey, reserve: self._reserve_repair_for(
                    group, person, survey, reserve
                ),
                stage_hook=lambda stage, detail: self._stage_hook(
                    group, stage, detail
                ),
            )
            previous_plan = group._ultra_plan
            outcome, attempt = self._maybe_replace_group(
                group.person, group, attempt, outcome
            )
            if attempt is not None and attempt is not previous_plan:
                group._ultra_plan = attempt
                if group.holder is not None:
                    group.holder.scratch_root = attempt.scratch.root
        except BaseException as unexpected:
            logger.exception(
                f"{group.person}: the ultra-parallel group worker failed"
            )
            error = f"the ultra-parallel group worker stopped unexpectedly: {unexpected}"
        finally:
            with self.cond:
                group.outcome = outcome
                group._ultra_attempt = attempt or group._ultra_plan
                group._ultra_error = error
                group._ultra_stage_done = True
                self.boundary.finish_stage_group(group.person)
                self._enqueue_ready_locked(group, outcome)

    # -- single publisher thread -----------------------------------------
    def _release_group_resources_locked(self, group) -> None:
        if group.claims_held:
            self.holders.pop(group.index, None)
            group.holder = None
            group.claims_held = False
            self.boundary.release_group(group.person)
        if getattr(group, "_ultra_gate_started", False):
            self._gate_ended(group.person)
            group._ultra_gate_started = False

    def _publisher_main(self) -> None:
        while True:
            with self.cond:
                while not self._publisher_queue and not self._publisher_closed:
                    self.cond.wait(0.05)
                if not self._publisher_queue:
                    if self._publisher_closed:
                        return
                    continue
                group, outcome = self._publisher_queue.popleft()
            try:
                self._publish_ready(group, outcome)
            except BaseException as unexpected:
                if isinstance(unexpected, (KeyboardInterrupt, SystemExit)):
                    raise
                logger.exception(
                    f"{group.person}: the serialized publisher failed unexpectedly"
                )
                reason = (
                    "the ultra-parallel group could not be published safely: "
                    f"{unexpected}"
                )
                if not any(item.person == group.person for item in self.left):
                    self.left.append(
                        PersonResult.failed(
                            group.person, reason, machine_fault=True
                        )
                    )
                self.engine._record_group_outcome(
                    group.person, "unfinished", reason
                )
            finally:
                with self.cond:
                    group._ultra_published = True
                    self._release_group_resources_locked(group)
                    group._ultra_released = True
                    group._ultra_active = False
                    self.cond.notify_all()

    def _publish_ready(self, group, outcome) -> None:
        engine = self.engine
        person = group.person
        boundary = self.boundary
        if getattr(group, "_ultra_pre_failed", None) is not None:
            result = group._ultra_pre_failed
            self.left.append(result)
            engine._record_group_outcome(person, "unfinished", result.reason)
            if result.reason:
                logger.error(f"{person}: {result.reason}")
            return
        if outcome is None:
            reason = getattr(group, "_ultra_error", "") or (
                "the ultra-parallel group worker left no result"
            )
            stop_now = self._stop_now()
            if stop_now is not None:
                reason = stop_now[0] or reason
            result = PersonResult.failed(person, reason, machine_fault=True)
            self.left.append(result)
            engine._record_group_outcome(person, "unfinished", reason)
            return
        stop_now = self._stop_now()
        if stop_now is not None or self._terminal_result is not None:
            reason = (
                stop_now[0]
                if stop_now is not None
                else (self._terminal_result.reason or "the run stopped")
            )
            if outcome.staged is not None:
                try:
                    outcome.scratch.cleanup()
                except Exception:
                    pass
            else:
                try:
                    outcome.scratch.cleanup()
                except Exception:
                    pass
            if not any(item.person == person for item in self.left):
                self.left.append(
                    PersonResult.failed(person, reason, machine_fault=True)
                )
            engine._record_group_outcome(person, "unfinished", reason)
            return
        previous_folders = getattr(engine, "_active_group_folders", ())
        previous_paths = getattr(engine, "_active_group_paths", ())
        engine._active_group_folders = tuple(group.folders or ())
        engine._active_group_paths = tuple(group.clip_paths)
        try:
            if outcome.result.handled:
                if outcome.staged is None:
                    _apply_records(engine, outcome.records)
                    _apply_messages(engine, outcome.messages)
                    _apply_day_look(engine, person, outcome.day_look)
                    result = outcome.result
                else:
                    attempt = group._ultra_attempt or group._ultra_plan
                    try:
                        result = publish_ultra_outcome(
                            engine, attempt, outcome
                        )
                    except HandoffStopRequested as stop_error:
                        reason = str(stop_error) or (
                            boundary.stop_reason() or "the cleanup stopped"
                        )
                        try:
                            outcome.scratch.cleanup()
                        except Exception:
                            pass
                        if not any(item.person == person for item in self.left):
                            self.left.append(
                                PersonResult.failed(
                                    person, reason, machine_fault=True
                                )
                            )
                        engine._record_group_outcome(
                            person, "unfinished", reason
                        )
                        self._publisher_stop_reason = reason
                        kind = (
                            "handoff"
                            if engine._handoff_stop_requested()
                            else "hard"
                        )
                        self._ensure_boundary_stop(reason, kind)
                        return
                stop_result = self._apply_result(group, result)
                if stop_result is not None and self._terminal_result is None:
                    self._terminal_result = stop_result
                    self._ensure_boundary_stop(
                        stop_result.reason or "the run stopped", "hard"
                    )
                return
            _apply_records(engine, outcome.records)
            _apply_messages(engine, outcome.messages)
            result = outcome.result
            stop_result = self._apply_result(group, result)
            if stop_result is not None and self._terminal_result is None:
                self._terminal_result = stop_result
                self._ensure_boundary_stop(
                    stop_result.reason or "the run stopped", "hard"
                )
        finally:
            engine._active_group_folders = previous_folders
            engine._active_group_paths = previous_paths

    # -- shutdown and main loop -----------------------------------------
    def _abort_groups(self, reason: str, kind: str) -> None:
        self.cancel_event.set()
        self._ensure_boundary_stop(reason, kind)
        self._reap_children()
        deadline = time.monotonic() + max(
            1.0, float(self.boundary.stop_join_seconds) + 1.0
        )
        for group in self.groups.values():
            thread = getattr(group, "_ultra_thread", None)
            if thread is not None and thread.is_alive():
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
        with self.cond:
            while (
                any(
                    getattr(group, "_ultra_active", False)
                    and not getattr(group, "_ultra_released", False)
                    for group in self.groups.values()
                )
                and time.monotonic() < deadline
            ):
                self.cond.wait(0.05)
            for group in self.groups.values():
                if getattr(group, "_ultra_released", False):
                    continue
                outcome = getattr(group, "outcome", None)
                if outcome is not None and outcome.staged is not None:
                    try:
                        outcome.scratch.cleanup()
                    except Exception:
                        pass
                elif getattr(group, "_ultra_plan", None) is not None and not getattr(
                    group, "_ultra_published", False
                ):
                    try:
                        group._ultra_plan.scratch.cleanup()
                    except Exception:
                        pass
        self._finish_publisher()

    def _finish_publisher(self) -> None:
        with self.cond:
            self._publisher_closed = True
            self.cond.notify_all()
        thread = self._publisher_thread
        if thread is not None and thread.is_alive():
            thread.join(
                timeout=max(5.0, float(self.boundary.stop_join_seconds) + 2.0)
            )

    def _run_day_wide(self) -> DayResult:
        engine = self.engine
        for index, plan in enumerate(self.plans):
            stop_now = self._stop_now()
            if stop_now is not None:
                reason, kind = stop_now
                self._ensure_boundary_stop(reason, kind)
                return self._stop_result(reason)
            plan_kind = self.kinds.get(index)
            if plan_kind not in ("holdwork", "nowork", "recorded"):
                continue
            if plan_kind == "holdwork":
                outcome = self._run_holdwork(plan)
            elif plan_kind == "nowork":
                outcome = self._run_nowork(plan)
            else:
                outcome = self._run_recorded(plan)
            if outcome is not None:
                return self._stop_after_barrier(outcome)
        work_groups = [
            group
            for group in self.groups.values()
            if self.kinds.get(group.index) == "work"
        ]
        if not work_groups:
            return engine._finish_exact_group_day(
                self.layout, self.plans, self.left
            )
        self._publisher_thread = threading.Thread(
            target=self._publisher_main,
            name="ultra-publisher",
            daemon=True,
        )
        self._publisher_thread.start()
        final_result: Optional[DayResult] = None
        try:
            while True:
                if self._terminal_result is not None:
                    final_result = self._terminal_result
                    reason = final_result.reason or "the run stopped"
                    self._abort_groups(reason, "hard")
                    return final_result
                stop_now = self._stop_now()
                if stop_now is not None:
                    reason, kind = stop_now
                    self._ensure_boundary_stop(reason, kind)
                    self._abort_groups(reason, kind)
                    return self._stop_result(reason)
                self._gate_poll()
                admission_stop = self._admit_available()
                if admission_stop is not None:
                    if not self._has_active_groups():
                        self._finish_publisher()
                        return admission_stop
                    self._terminal_result = admission_stop
                    continue
                if (
                    self._gate_closed
                    and not self._has_active_groups()
                    and any(
                        not getattr(group, "_ultra_released", False)
                        for group in self.groups.values()
                    )
                ):
                    self._gate_closed = False
                    continue
                if all(
                    getattr(group, "_ultra_released", False)
                    for group in self.groups.values()
                ):
                    break
                with self.cond:
                    self.cond.wait(timeout=0.02)
        finally:
            if not self._publisher_closed:
                self._finish_publisher()
        if self._publisher_stop_reason and self._terminal_result is None:
            return self._stop_result(self._publisher_stop_reason)
        if self._terminal_result is not None:
            return self._terminal_result
        return engine._finish_exact_group_day(
            self.layout, self.plans, self.left
        )

    def run(self) -> DayResult:
        return self._run_day_wide()

# ---------------------------------------------------------------------------
# Command entry and default Windows environment
# ---------------------------------------------------------------------------

@dataclass
class EngineBundle:
    engine: DayCleanup
    shutdown: Optional[Callable[[], Tuple[bool, str]]] = None


class DefaultProcessEnvironment:
    """Real Windows command environment, resolved lazily for test seams."""

    def acquire_token(self):
        return cp.RunToken()

    def build_snapshot(self, request, discover):
        import daily_cleanup

        tool_path = daily_cleanup.tool_path_from_settings()
        return cr.build_approved_snapshot(
            request.profile,
            discover=discover,
            tool_path=tool_path,
        )

    def validate_day_folder(self, path: str) -> str:
        import daily_cleanup

        if not path or not os.path.isdir(str(path)):
            return f"'{path}' is not a folder, so nothing was processed."
        if not daily_cleanup.is_day_folder(str(path)):
            return (
                f"'{os.path.basename(os.path.normpath(str(path)))}' does not end "
                "in a Recording Day's date, so it is not a Day Folder. Nothing "
                "was processed."
            )
        return ""

    def reboot_blocked(self) -> bool:
        from . import handoff

        try:
            return bool(
                handoff.handoff_blocks_new_work("daily_cleanup")
                or handoff.handoff_stop_requested("daily_cleanup")
            )
        except Exception:
            return True

    def external_stop(self) -> bool:
        return self.reboot_blocked()

    @contextlib.contextmanager
    def day_folder_lease(self, day_folder: str):
        import daily_cleanup

        with daily_cleanup.day_folder_lease(str(day_folder), require_local=True):
            yield

    def build_engine(
        self,
        day_folder: str,
        snapshot: "cr.ApprovedSnapshot",
        boundary: UltraRunBoundary,
    ) -> EngineBundle:
        import daily_cleanup
        from . import cleanup_gate, cleanup_stop, config
        from .cleanup_engine import disk_rule_from_settings

        settings = config.Config()
        rule = disk_rule_from_settings()
        stop_boundary = cleanup_stop.CleanupStopBoundary(
            "daily_cleanup", str(day_folder)
        )
        gate = cleanup_gate.ProcessingGate(
            mode=settings.cleanup_gate,
            threshold=settings.cleanup_gate_count,
            settle_seconds=settings.cleanup_gate_settle_seconds,
            poll_seconds=settings.cleanup_gate_poll_seconds,
            stop_requested=boundary.stop.stop_requested,
        )
        targets = tuple(
            snapshot.targets[key].target for key in sorted(snapshot.targets)
        )

        def hardware_check():
            ready = bool(targets)
            return hw.HardwareReadiness(
                ready=ready,
                targets=targets,
                eligible=(),
                skips=(),
                failures=(),
                report=(
                    "Ultra-parallel approved capacity snapshot.",
                    "Fresh bindings were proved before the Day Folder was read.",
                ),
                problem="" if ready else "no approved hardware target is available",
                recording_reason=(
                    "approved targets ready" if ready else "no approved target"
                ),
                recording_ready=ready,
            )

        engine_holder: Dict[str, Any] = {}

        def resolve_approved_target(_target, box):
            engine_obj = engine_holder.get("engine")
            group_key = (
                getattr(engine_obj, "_attempt_person", "") if engine_obj else ""
            )
            selected = boundary.assign_target_for_box(group_key, box)
            if selected is None:
                return None
            return selected[1]

        processor = UltraDayProcessor(boundary)
        engine = daily_cleanup.DayCleanup(
            str(day_folder),
            tool_path=daily_cleanup.tool_path_from_settings(),
            hardware_target_resolver=resolve_approved_target,
            untrunc_path=daily_cleanup.untrunc_path_from_settings(),
            disk_warn_bytes=rule.warn_bytes,
            disk_stop_bytes=rule.stop_bytes,
            ignore_disk_constraints=rule.ignore,
            empty_clips=settings.empty_clips,
            pictureless_day_file=settings.pictureless_day_file,
            thin_days=settings.thin_days,
            stray_day_file=settings.stray_day_file,
            leftover_originals=settings.leftover_originals,
            merge_leftovers=bool(getattr(boundary, "merge_leftovers", False)),
            gate=gate,
            stop_requested=boundary.stop.stop_requested,
            mutation_guard=stop_boundary.mutation_guard,
            process_supervisor=stop_boundary.supervisor,
            hardware_only=True,
            hardware_check=hardware_check,
            resource_ledger=boundary,
            resource_target_key=None,
            ultra_processor=processor,
        )
        engine_holder["engine"] = engine

        def shutdown() -> Tuple[bool, str]:
            tools_ok, tools_reason = stop_boundary.shutdown_tools()
            stop_boundary.mark_durable_boundary(safe=tools_ok)
            if boundary.stop_requested and engine._handoff_stop_requested():
                if tools_ok:
                    stop_boundary.acknowledge_safe_stop()
            return tools_ok, tools_reason

        return EngineBundle(engine=engine, shutdown=shutdown)


def _emit_result(emit: Callable[[str], None], result: DayResult) -> None:
    for message in result.messages:
        emit(message)
    summary = getattr(result, "summary", None)
    if summary is not None:
        emit("Day summary")
        for line in summary.report_lines():
            emit(f"  {line}")
    ending = getattr(result, "ending_line", None)
    if callable(ending):
        emit(ending())
    elif result.reason:
        emit(result.reason)


def _exit_code_for_result(result: DayResult) -> int:
    code = int(getattr(result, "exit_code", EXIT_HOLD))
    if code == 0:
        return EXIT_READY
    if code == 2:
        return EXIT_MALFORMED
    return EXIT_HOLD


def _shutdown_bundle(bundle) -> Tuple[bool, str]:
    """Ask one engine bundle to confirm its owned children stopped."""
    shutdown = getattr(bundle, "shutdown", None)
    if shutdown is None:
        return True, ""
    try:
        outcome = shutdown()
    except Exception as error:
        return False, f"shutdown raised {error}"
    if isinstance(outcome, tuple) and len(outcome) >= 2:
        return bool(outcome[0]), str(outcome[1] or "")
    if isinstance(outcome, bool):
        return outcome, "" if outcome else "shutdown returned no confirmation"
    return False, "shutdown returned no confirmation"


def run_process(
    request,
    *,
    emit: Callable[[str], None] = print,
    discover: Optional[Callable[[], Any]] = None,
    environment: Optional[Any] = None,
) -> int:
    """Run the explicit reviewed ``--process`` command for one Day Folder."""
    env = environment or DefaultProcessEnvironment()
    if getattr(request, "action", "") != "process":
        emit(
            "Ultra-parallel processing needs the --process action; no Day Folder "
            "was checked and no cleanup started."
        )
        return EXIT_MALFORMED
    day_folder = getattr(request, "day_folder", None)
    if not day_folder:
        emit(
            "Ultra-parallel --process requires exactly one Day Folder; no Day "
            "Folder was checked and no cleanup started."
        )
        return EXIT_MALFORMED

    token = env.acquire_token()
    acquired = False
    children_confirmed = True
    try:
        try:
            token.acquire()
            acquired = True
        except cp.CapacityTokenBusy as error:
            emit("Ultra-parallel processing: run token held")
            emit(
                f"{error}. No Day Folder was checked, no capacity was used and "
                "no cleanup started."
            )
            return EXIT_HOLD
        except cp.CapacityHoldError as error:
            emit("Ultra-parallel processing: run token unavailable")
            emit(
                f"{error}. No Day Folder was checked and no cleanup started."
            )
            return EXIT_HOLD

        try:
            snapshot = env.build_snapshot(request, discover)
        except cp.CapacityProfileError as error:
            emit("Ultra-parallel processing: malformed managed capacity profile")
            emit(
                f"{error}. No Day Folder was checked and no cleanup started."
            )
            return EXIT_MALFORMED
        except cp.CapacityHoldError as error:
            emit("Ultra-parallel processing: capacity identification did not pass")
            emit(f"{error}")
            emit("No Day Folder was checked and no cleanup started.")
            return EXIT_HOLD

        # A processing invocation is allowed to configure the ordinary
        # rotating cleanup log; non-processing ultra actions stay console-only
        # and never create a log file.
        try:
            import daily_cleanup

            configure_logging = getattr(daily_cleanup, "configure_logging", None)
            if callable(configure_logging):
                configure_logging()
        except Exception as error:
            logger.warning(f"Cleanup log could not be configured: {error}")

        folder_problem = env.validate_day_folder(str(day_folder))
        if folder_problem:
            emit(folder_problem)
            return EXIT_MALFORMED
        if env.reboot_blocked():
            emit(
                "A planned Windows reboot handoff is in progress; refusing to "
                "start ultra-parallel processing. No cleanup started."
            )
            return EXIT_HOLD

        boundary = UltraRunBoundary(
            snapshot,
            external_stop=env.external_stop,
            merge_leftovers=bool(getattr(request, "merge_leftovers", False)),
        )
        try:
            with env.day_folder_lease(str(day_folder)):
                if env.reboot_blocked() or boundary.stop_requested:
                    emit(
                        "A planned Windows reboot handoff started before the Day "
                        "Folder lease was held; stopping before any work."
                    )
                    return EXIT_HOLD
                bundle = env.build_engine(str(day_folder), snapshot, boundary)
                engine = bundle.engine
                try:
                    result = engine.run()
                except KeyboardInterrupt:
                    boundary.request_stop(
                        "the operator stopped ultra-parallel processing",
                        kind="hard",
                    )
                    tools_ok, tools_reason = _shutdown_bundle(bundle)
                    children_confirmed = tools_ok
                    if not tools_ok:
                        logger.warning(
                            "Owned cleanup tools could not be confirmed stopped "
                            f"({tools_reason}); the run token stays held."
                        )
                    emit(
                        "Ultra-parallel processing stopped by the operator; "
                        "committed results were kept and no new work was started."
                    )
                    return EXIT_HOLD
                except BaseException:
                    tools_ok, tools_reason = _shutdown_bundle(bundle)
                    children_confirmed = tools_ok
                    if not tools_ok:
                        logger.warning(
                            "Owned cleanup tools could not be confirmed stopped "
                            f"({tools_reason}); the run token stays held."
                        )
                    raise
                tools_ok, tools_reason = _shutdown_bundle(bundle)
                children_confirmed = tools_ok
                if not tools_ok:
                    logger.warning(
                        "Owned cleanup tools could not be confirmed stopped "
                        f"({tools_reason}); no safe stop is acknowledged and "
                        "the run token stays held."
                    )
                _emit_result(emit, result)
                if not tools_ok:
                    return EXIT_HOLD
                return _exit_code_for_result(result)
        except folder_lease.FolderLeaseRefused as error:
            emit(folder_lease.ALREADY_RUNNING_MESSAGE if isinstance(error, folder_lease.FolderLeaseBusy) else str(error))
            return EXIT_HOLD
    finally:
        if acquired:
            if children_confirmed:
                try:
                    token.release()
                except Exception:
                    pass
            else:
                # Keep the machine-wide token held (until this process exits)
                # when owned children could not be confirmed gone.
                _HELD_TOKENS.append(token)
