"""Bounded disposable capacity measurement for ultra-parallel Daily Cleanup.

This module owns only disposable encode trials, measured evidence and the
proposed policy refresh.  It never scans or opens a Recording Day, never writes
a day note or log, and never silently approves capacity.

Deterministic tests inject the readiness resolver, environment reader,
benchmark backend, clock, free-space probe and id generator.  No live hardware
or Day Folder is needed for the command-level tests.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import platform
import re
import statistics
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import capacity_profile as cp
from . import cleanup_checks
from . import cleanup_engine
from . import clip_normalizer
from . import hardware_encoding as hw

EXIT_READY = 0
EXIT_HOLD = 1
EXIT_MALFORMED = 2

PLAN_DEFAULT = "default-focus-pair-mixed"
PLAN_EXPLICIT = "explicit-cumulative"

GENERATOR_ID = "ffmpeg-lavfi-gradients-testsrc2-v2"
GENERATOR_VERSION = 2
FIXTURE_SEED = 20261228
FIXTURE_PICTURE_COUNT = 900
FIXTURE_PICTURE_RATE = 30
FIXTURE_SECONDS = 30
FIXTURE_SOUND_RATE = 48000
FIXTURE_SOUND_CHANNELS = 2
FIXTURE_EXPECTED_SAMPLES = 1_440_000

DISK_LIMIT_BYTES = 8 * 1024 ** 3
HEADROOM_BYTES = 4 * 1024 ** 3
PER_ARTIFACT_BYTES = 256 * 1024 ** 2
DIAGNOSTIC_BYTES = 64 * 1024
EVIDENCE_DIAGNOSTIC_CHARS = 2048

_HELD_TOKENS: List[Any] = []


class MeasurementCommandError(cp.CapacityProfileError):
    """Malformed target or conflicting request discovered during resolution."""


class MeasurementHold(cp.CapacityHoldError):
    """An operational hold that leaves the previous profile coherent."""


@dataclass(frozen=True)
class BenchmarkLimits:
    max_adapters: int = 4
    max_children: int = cp.MAX_CAPACITY_SLOTS
    max_rows: int = 32
    repeats: int = 2
    encode_seconds: float = 300.0
    validate_seconds: float = 300.0
    overall_seconds: float = 7200.0
    min_overlap_ms: int = cp.MIN_COMMON_WINDOW_MS
    min_positive_intervals: int = cp.MIN_POSITIVE_INTERVALS
    max_scratch_bytes: int = DISK_LIMIT_BYTES
    headroom_bytes: int = HEADROOM_BYTES
    per_artifact_bytes: int = PER_ARTIFACT_BYTES
    diagnostic_bytes: int = DIAGNOSTIC_BYTES


# ---------------------------------------------------------------------------
# Fixture and canonical production recipe helpers
# ---------------------------------------------------------------------------

def _fixture_content_digest(name: str, width: int, height: int) -> str:
    payload = {
        "generator_id": GENERATOR_ID,
        "generator_version": GENERATOR_VERSION,
        "seed": FIXTURE_SEED,
        "name": name,
        "width": width,
        "height": height,
        "picture_count": FIXTURE_PICTURE_COUNT,
        "picture_rate": FIXTURE_PICTURE_RATE,
        "sound_sample_rate": FIXTURE_SOUND_RATE,
        "sound_channels": FIXTURE_SOUND_CHANNELS,
        "expected_samples": FIXTURE_EXPECTED_SAMPLES,
    }
    return hashlib.sha256(cp.canonical_json_bytes(payload)).hexdigest()


def fixture_variants() -> Tuple[dict, ...]:
    """Return the fixed deterministic disposable fixture descriptor list."""
    specs = (
        ("wide", 960, 540),
        ("portrait", 540, 960),
        # Square uses the ordinary fit-and-pad path over the landscape source.
        ("square", 960, 540),
    )
    variants = []
    for name, width, height in specs:
        variants.append(
            {
                "name": name,
                "width": width,
                "height": height,
                "picture_count": FIXTURE_PICTURE_COUNT,
                "picture_rate": FIXTURE_PICTURE_RATE,
                "sound_sample_rate": FIXTURE_SOUND_RATE,
                "sound_channels": FIXTURE_SOUND_CHANNELS,
                "expected_samples": FIXTURE_EXPECTED_SAMPLES,
                "content_digest": _fixture_content_digest(name, width, height),
            }
        )
    return tuple(variants)


def fixture_descriptor() -> dict:
    return {
        "generator_id": GENERATOR_ID,
        "generator_version": GENERATOR_VERSION,
        "seed": FIXTURE_SEED,
        "variants": [dict(item) for item in fixture_variants()],
    }


def _box_shape(box_name: str) -> clip_normalizer.PictureShape:
    if box_name == "wide":
        return clip_normalizer.LANDSCAPE
    if box_name == "portrait":
        return clip_normalizer.PORTRAIT
    if box_name == "square":
        return clip_normalizer.SQUARE
    raise MeasurementCommandError(f"unknown Day Box '{box_name}'")


# ---------------------------------------------------------------------------
# Readiness and plan construction
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ReadyResolution:
    targets: Dict[str, hw.HardwareTarget] = field(default_factory=dict)
    reasons: Dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class TargetDetail:
    adapter_key: str
    backend: str
    encoder: str
    box: str
    recipe_digest: str
    selector: str
    readiness: str
    reason: str

    def evidence_dict(self) -> dict:
        return {
            "adapter_key": self.adapter_key,
            "backend": self.backend,
            "encoder": self.encoder,
            "box": self.box,
            "recipe_digest": self.recipe_digest,
            "selector": self.selector,
            "readiness": self.readiness,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class PlannedRow:
    phase: str
    vector: Tuple[Tuple[str, int], ...]
    lane: str

    def vector_dict(self) -> Dict[str, int]:
        return {key: count for key, count in self.vector}

    @property
    def total(self) -> int:
        return sum(count for _key, count in self.vector)


@dataclass(frozen=True)
class MeasurementPlan:
    name: str
    rows: Tuple[PlannedRow, ...]
    ceiling: Dict[str, int]
    ready_targets: Dict[str, hw.HardwareTarget]
    target_details: Dict[str, TargetDetail]
    adapter_order: Tuple[str, ...]
    extra_adapters: Tuple[str, ...] = ()
    coverage_notes: Tuple[str, ...] = ()


def _target_detail_from_target(key: str, target: hw.HardwareTarget, *, readiness: str = "ready", reason: str = "serial one-encode readiness passed") -> TargetDetail:
    adapter, encoder, box = cp.split_target_key(key)
    return TargetDetail(
        adapter_key=adapter,
        backend=target.backend,
        encoder=encoder,
        box=box,
        recipe_digest=hw.production_recipe_digest(target),
        selector=target.binding.selector,
        readiness=readiness,
        reason=reason,
    )


def _pseudo_target_for_candidate(candidate: hw.HardwareCandidate, box_name: str) -> hw.HardwareTarget:
    return hw.HardwareTarget(
        adapter=candidate.adapter,
        encoder=candidate.encoder,
        backend=candidate.backend,
        binding=candidate.binding,
        recipe=hw.recipe_for(candidate.encoder, _box_shape(box_name)),
    )


def _candidate_for_key(
    plan: hw.HardwarePlan, key: str
) -> Tuple[Optional[hw.HardwareCandidate], str, str, str]:
    adapter, encoder, box = cp.split_target_key(key)
    for candidate in plan.candidates:
        if (
            cp.adapter_key(candidate.adapter.identity) == adapter
            and candidate.encoder.name == encoder
        ):
            return candidate, adapter, encoder, box
    return None, adapter, encoder, box


def _target_order_key(
    key: str, plan: hw.HardwarePlan, adapter_order: Sequence[str]
) -> Tuple[int, int, int, int]:
    adapter, encoder, box = cp.split_target_key(key)
    try:
        adapter_index = list(adapter_order).index(adapter)
    except ValueError:
        adapter_index = len(adapter_order)
    box_index = cp.BOX_NAMES.index(box)
    ladder_index = 999
    family_rank = 1
    for candidate in plan.candidates:
        if (
            cp.adapter_key(candidate.adapter.identity) == adapter
            and candidate.encoder.name == encoder
        ):
            ladder_index = list(clip_normalizer.ENCODER_LADDER).index(candidate.encoder)
            family_rank = 0 if candidate.encoder.family == clip_normalizer.FAMILY_H265 else 1
            break
    return (adapter_index, box_index, family_rank, ladder_index)


def _round_robin_units(
    target_order: Sequence[str], counts: Dict[str, int], adapter_order: Sequence[str]
) -> List[str]:
    """Return the stable cumulative session addition order."""
    remaining = {key: int(counts.get(key, 0)) for key in target_order}
    by_adapter: Dict[str, List[str]] = {}
    for key in target_order:
        adapter = key.split("/", 1)[0]
        by_adapter.setdefault(adapter, []).append(key)
    cursors = {adapter: 0 for adapter in adapter_order}
    units: List[str] = []
    while any(remaining[key] > 0 for key in target_order):
        progressed = False
        for adapter in adapter_order:
            keys = by_adapter.get(adapter, [])
            if not keys:
                continue
            for _ in range(len(keys)):
                index = cursors.get(adapter, 0) % len(keys)
                key = keys[index]
                cursors[adapter] = index + 1
                if remaining.get(key, 0) > 0:
                    remaining[key] -= 1
                    units.append(key)
                    progressed = True
                    break
        if not progressed:
            break
    return units


def _add_vector_prefix(
    rows: List[PlannedRow],
    seen_joint: set,
    vector: Dict[str, int],
    *,
    lane: str,
    phase: str = "joint",
) -> bool:
    normalized = tuple(sorted((key, count) for key, count in vector.items() if count > 0))
    if not normalized:
        return False
    if phase == "joint":
        if normalized in seen_joint:
            return False
        seen_joint.add(normalized)
    rows.append(PlannedRow(phase=phase, vector=normalized, lane=lane))
    return True


def build_default_plan(
    inventory: hw.RawInventory,
    hardware_plan: hw.HardwarePlan,
    resolution: ReadyResolution,
    limits: BenchmarkLimits = BenchmarkLimits(),
) -> MeasurementPlan:
    adapters = sorted(
        hardware_plan.adapters, key=lambda adapter: cp.adapter_key(adapter.identity)
    )
    chosen_by_adapter: Dict[str, Dict[str, hw.HardwareTarget]] = {}
    ordered_ready_adapters: List[str] = []
    for adapter in adapters:
        adapter_key = cp.adapter_key(adapter.identity)
        candidates = [
            (index, candidate)
            for index, candidate in enumerate(hardware_plan.candidates)
            if candidate.adapter.identity == adapter.identity
        ]
        candidates.sort(
            key=lambda item: (
                0 if item[1].encoder.family == clip_normalizer.FAMILY_H265 else 1,
                item[0],
            )
        )
        chosen: Dict[str, hw.HardwareTarget] = {}
        for box_name in cp.BOX_NAMES:
            for _index, candidate in candidates:
                key = cp.target_key(adapter_key, candidate.encoder.name, box_name)
                if key in resolution.targets:
                    chosen[box_name] = resolution.targets[key]
                    break
        if chosen:
            chosen_by_adapter[adapter_key] = chosen
            ordered_ready_adapters.append(adapter_key)

    selected = ordered_ready_adapters[: limits.max_adapters]
    extras = tuple(ordered_ready_adapters[limits.max_adapters :])
    ready_targets: Dict[str, hw.HardwareTarget] = {}
    details: Dict[str, TargetDetail] = {}
    chosen_keys_by_adapter: Dict[str, List[str]] = {}
    focus_by_adapter: Dict[str, str] = {}
    for adapter_key in selected:
        chosen = chosen_by_adapter[adapter_key]
        keys: List[str] = []
        for box_name in cp.BOX_NAMES:
            target = chosen.get(box_name)
            if target is None:
                continue
            key = cp.target_key(adapter_key, target.encoder.name, box_name)
            keys.append(key)
            ready_targets[key] = target
            details[key] = _target_detail_from_target(key, target)
        chosen_keys_by_adapter[adapter_key] = keys
        for box_name in cp.BOX_NAMES:
            focus = chosen.get(box_name)
            if focus is not None:
                focus_by_adapter[adapter_key] = cp.target_key(
                    adapter_key, focus.encoder.name, box_name
                )
                break

    if not ready_targets:
        return MeasurementPlan(
            name=PLAN_DEFAULT,
            rows=(),
            ceiling={},
            ready_targets={},
            target_details={},
            adapter_order=(),
            extra_adapters=extras,
            coverage_notes=tuple(
                f"{key}: {reason}" for key, reason in sorted(resolution.reasons.items())
            ),
        )

    # The mixed lane keeps one count per resulting (adapter, encoder, Box)
    # target (at most 12).  The evidence trial ceiling adds one more count on
    # each adapter's focus target for the separate same-target pair lane.
    mixed_lane_vector: Dict[str, int] = {}
    for adapter_key in selected:
        for key in chosen_keys_by_adapter[adapter_key]:
            mixed_lane_vector[key] = 1
    ceiling: Dict[str, int] = dict(mixed_lane_vector)
    for adapter_key in selected:
        focus = focus_by_adapter.get(adapter_key)
        if focus is not None:
            ceiling[focus] = ceiling.get(focus, 0) + 1
    if sum(ceiling.values()) > limits.max_children:
        raise MeasurementHold(
            "the default trial plan would exceed the "
            f"{limits.max_children}-child benchmark ceiling"
        )

    all_keys_order = [
        key
        for adapter_key in selected
        for key in chosen_keys_by_adapter[adapter_key]
    ]
    rows: List[PlannedRow] = []
    seen_joint: set = set()
    baseline_added: set = set()
    for adapter_key in selected:
        focus = focus_by_adapter.get(adapter_key)
        if focus is None:
            continue
        if focus not in baseline_added:
            rows.append(
                PlannedRow(
                    phase="baseline",
                    vector=((focus, 1),),
                    lane="baseline",
                )
            )
            baseline_added.add(focus)
        pair_vector = {focus: 2}
        if pair_vector.get(focus, 0) <= ceiling.get(focus, 0):
            _add_vector_prefix(rows, seen_joint, pair_vector, lane="pair")
    for key in all_keys_order:
        if key in baseline_added:
            continue
        rows.append(
            PlannedRow(phase="baseline", vector=((key, 1),), lane="baseline")
        )
        baseline_added.add(key)

    units = _round_robin_units(all_keys_order, mixed_lane_vector, selected)
    prefix: Dict[str, int] = {}
    for unit in units:
        prefix[unit] = prefix.get(unit, 0) + 1
        if sum(prefix.values()) < 2:
            continue
        _add_vector_prefix(rows, seen_joint, dict(prefix), lane="mixed")
    if len(rows) > limits.max_rows:
        raise MeasurementHold(
            f"the default trial plan has {len(rows)} rows, above the "
            f"{limits.max_rows}-row benchmark bound"
        )
    return MeasurementPlan(
        name=PLAN_DEFAULT,
        rows=tuple(rows),
        ceiling=ceiling,
        ready_targets=ready_targets,
        target_details=details,
        adapter_order=tuple(selected),
        extra_adapters=extras,
        coverage_notes=tuple(
            f"{key}: {reason}" for key, reason in sorted(resolution.reasons.items())
        ),
    )


def build_explicit_plan(
    trials: Sequence[Tuple[str, int]],
    inventory: hw.RawInventory,
    hardware_plan: hw.HardwarePlan,
    resolution: ReadyResolution,
    limits: BenchmarkLimits = BenchmarkLimits(),
) -> MeasurementPlan:
    if not trials:
        raise MeasurementCommandError("--trial requires at least one target")
    if sum(count for _key, count in trials) > limits.max_children:
        raise MeasurementCommandError(
            "the --trial counts add up to more than "
            f"{limits.max_children} simultaneous encodes"
        )
    # One explicit trial entry automatically covers all three Day Boxes for
    # that adapter/encoder: wide, portrait and square.  Missing ready boxes
    # inherit the largest count given for that adapter/encoder.
    expanded: Dict[str, int] = {key: count for key, count in trials}
    base_counts: Dict[Tuple[str, str], int] = {}
    for key, count in trials:
        adapter, encoder, _box = cp.split_target_key(key)
        base = (adapter, encoder)
        base_counts[base] = max(base_counts.get(base, 0), int(count))
    for (adapter, encoder), count in base_counts.items():
        for box_name in cp.BOX_NAMES:
            other = cp.target_key(adapter, encoder, box_name)
            if other in expanded:
                continue
            if other in resolution.targets:
                expanded[other] = count
    trials = tuple(expanded.items())
    if sum(count for _key, count in trials) > limits.max_children:
        raise MeasurementCommandError(
            "the --trial counts after covering every Day Box add up to more than "
            f"{limits.max_children} simultaneous encodes"
        )
    adapter_order = sorted(
        {
            cp.adapter_key(adapter.identity)
            for adapter in hardware_plan.adapters
            if any(cp.split_target_key(key)[0] == cp.adapter_key(adapter.identity) for key, _ in trials)
        }
    )
    ordered_trials = sorted(
        trials,
        key=lambda item: _target_order_key(item[0], hardware_plan, adapter_order),
    )
    ready_targets: Dict[str, hw.HardwareTarget] = {}
    details: Dict[str, TargetDetail] = {}
    for key, count in ordered_trials:
        if not isinstance(count, int) or count < 1 or count > limits.max_children:
            raise MeasurementCommandError(f"invalid trial count for '{key}'")
        candidate, adapter_key, encoder, box = _candidate_for_key(hardware_plan, key)
        if candidate is None:
            raise MeasurementCommandError(
                f"Unknown or wrong-vendor --trial target '{key}' for the current "
                "inventory; it does not bind to an eligible physical adapter."
            )
        if key in resolution.targets:
            target = resolution.targets[key]
            ready_targets[key] = target
            details[key] = _target_detail_from_target(key, target)
        else:
            pseudo = _pseudo_target_for_candidate(candidate, box)
            reason = resolution.reasons.get(
                key, "serial one-encode readiness did not pass"
            )
            details[key] = _target_detail_from_target(
                key, pseudo, readiness="failed", reason=reason
            )
    ceiling = {key: count for key, count in ordered_trials}
    if sum(ceiling.values()) > limits.max_children:
        raise MeasurementCommandError(
            f"the trial ceiling exceeds {limits.max_children} children"
        )
    rows: List[PlannedRow] = []
    seen_joint: set = set()
    # Baselines in stable target order.
    for key in sorted(
        ceiling, key=lambda item: _target_order_key(item, hardware_plan, adapter_order)
    ):
        rows.append(
            PlannedRow(phase="baseline", vector=((key, 1),), lane="baseline")
        )
    target_order = sorted(
        ceiling, key=lambda item: _target_order_key(item, hardware_plan, adapter_order)
    )
    units = _round_robin_units(target_order, ceiling, adapter_order)
    prefix: Dict[str, int] = {}
    for unit in units:
        prefix[unit] = prefix.get(unit, 0) + 1
        if sum(prefix.values()) < 2:
            continue
        _add_vector_prefix(rows, seen_joint, dict(prefix), lane="explicit")
    if len(rows) > limits.max_rows:
        raise MeasurementHold(
            f"the explicit trial plan has {len(rows)} rows, above the "
            f"{limits.max_rows}-row benchmark bound"
        )
    return MeasurementPlan(
        name=PLAN_EXPLICIT,
        rows=tuple(rows),
        ceiling=ceiling,
        ready_targets=ready_targets,
        target_details=details,
        adapter_order=tuple(adapter_order),
        coverage_notes=tuple(
            f"{key}: {reason}" for key, reason in sorted(resolution.reasons.items())
        ),
    )


def plan_from_previous_evidence(
    evidence: dict,
    inventory: hw.RawInventory,
    hardware_plan: hw.HardwarePlan,
    resolution: ReadyResolution,
) -> MeasurementPlan:
    strategy = evidence["plan_strategy"]
    ceiling = {key: int(value) for key, value in evidence["trial_ceiling"].items()}
    ready_targets: Dict[str, hw.HardwareTarget] = {}
    details: Dict[str, TargetDetail] = {}
    for key in ceiling:
        if key not in resolution.targets:
            raise MeasurementHold(
                f"Previously selected target '{key}' no longer resolves to a "
                "ready physical binding. List targets and request a new --trial "
                "vector; no profile was replaced."
            )
        ready_targets[key] = resolution.targets[key]
        details[key] = _target_detail_from_target(key, resolution.targets[key])
    rows: List[PlannedRow] = []
    for item in strategy["rows"]:
        vector = tuple(
            sorted((key, int(value)) for key, value in item["vector"].items())
        )
        rows.append(
            PlannedRow(phase=item["phase"], vector=vector, lane=item["lane"])
        )
    adapter_order = sorted({key.split("/", 1)[0] for key in ceiling})
    return MeasurementPlan(
        name=strategy["name"],
        rows=tuple(rows),
        ceiling=ceiling,
        ready_targets=ready_targets,
        target_details=details,
        adapter_order=tuple(adapter_order),
        coverage_notes=tuple(
            f"{key}: {reason}" for key, reason in sorted(resolution.reasons.items())
        ),
    )


# ---------------------------------------------------------------------------
# Real readiness and environment collection (faked in deterministic tests)
# ---------------------------------------------------------------------------

def resolve_ready_targets(
    inventory: hw.RawInventory,
    hardware_plan: hw.HardwarePlan,
    tool_path: str,
    limits: BenchmarkLimits = BenchmarkLimits(),
) -> ReadyResolution:
    probe = hw.HardwareProbe(tool_path=tool_path)
    targets: Dict[str, hw.HardwareTarget] = {}
    reasons: Dict[str, str] = {}
    for box_name in cp.BOX_NAMES:
        shape = _box_shape(box_name)
        readiness = probe.check(box=shape)
        if readiness.tool_problem:
            raise MeasurementHold(
                f"The recording tool is not ready: {readiness.problem}; no "
                "benchmark ran and no profile was replaced."
            )
        for target in readiness.targets:
            key = cp.target_key(
                cp.adapter_key(target.adapter.identity),
                target.encoder.name,
                box_name,
            )
            targets[key] = target
        for failure in readiness.failures:
            reasons[f"{box_name}:{failure.subject}"] = failure.reason
        for skip in readiness.skips:
            reasons[f"{box_name}:{skip.subject}"] = skip.reason
    return ReadyResolution(targets=targets, reasons=reasons)


def _tool_version_and_digest(tool_path: str, runner=None) -> Tuple[str, str]:
    run = runner or hw.run_command
    outcome = run([tool_path, "-hide_banner", "-version"], 30.0)
    if outcome.timed_out:
        raise MeasurementHold(
            f"The recording tool '{tool_path}' timed out while identifying itself; "
            "no benchmark ran."
        )
    if outcome.start_error:
        raise MeasurementHold(
            f"The recording tool '{tool_path}' could not be started "
            f"({clip_normalizer.bounded_capture.bounded_text(outcome.start_error)}); "
            "no benchmark ran."
        )
    version = ""
    for line in outcome.output.splitlines():
        stripped = line.strip()
        if stripped:
            version = stripped.split(" Copyright", 1)[0].strip()
            break
    if outcome.return_code != 0 or not version:
        raise MeasurementHold(
            f"The recording tool '{tool_path}' did not identify itself reliably "
            f"(status {outcome.return_code}); no benchmark ran."
        )
    located = shutil_which(tool_path) or tool_path
    digest = ""
    try:
        hasher = hashlib.sha256()
        with open(located, "rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
        digest = hasher.hexdigest()
    except OSError as error:
        raise MeasurementHold(
            f"The recording tool's executable identity could not be read "
            f"({error}); no benchmark ran."
        ) from None
    return version, digest


def shutil_which(command: str) -> Optional[str]:
    import shutil

    return shutil.which(command)


def _windows_driver_fields(instance_id: str) -> Tuple[str, str]:
    if sys.platform != "win32":
        return "", ""
    try:
        import winreg

        path = rf"SYSTEM\CurrentControlSet\Enum\{instance_id}"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
            try:
                driver_id = str(winreg.QueryValueEx(key, "Driver")[0])
            except OSError:
                driver_id = ""
            try:
                driver_version = str(winreg.QueryValueEx(key, "DriverVersion")[0])
            except OSError:
                driver_version = ""
        # The device instance's DriverVersion value is often absent; the
        # installed version lives under the class key named by Driver.
        if driver_id and not driver_version:
            class_path = (
                rf"SYSTEM\CurrentControlSet\Control\Class\{driver_id}"
            )
            try:
                with winreg.OpenKey(
                    winreg.HKEY_LOCAL_MACHINE, class_path
                ) as key:
                    driver_version = str(
                        winreg.QueryValueEx(key, "DriverVersion")[0]
                    )
            except OSError:
                driver_version = ""
        return driver_id, driver_version
    except Exception:
        return "", ""


def default_now_utc() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


_utc_text = cp.utc_text


def collect_environment(
    inventory: hw.RawInventory,
    hardware_plan: hw.HardwarePlan,
    targets: Dict[str, hw.HardwareTarget],
    tool_path: str,
    runner=None,
) -> dict:
    version, digest = _tool_version_and_digest(tool_path, runner=runner)
    adapters: Dict[str, dict] = {}
    for adapter in hardware_plan.adapters:
        key = cp.adapter_key(adapter.identity)
        driver_id, driver_version = _windows_driver_fields(adapter.identity)
        cuda_selector = None
        if adapter.backend == hw.BACKEND_NVENC:
            for candidate in hardware_plan.candidates:
                if (
                    candidate.adapter.identity == adapter.identity
                    and candidate.binding.cuda_ordinal is not None
                ):
                    cuda_selector = int(candidate.binding.cuda_ordinal)
                    break
        adapters[key] = {
            "display_name": adapter.description,
            "pnp_id": cp.canonical_pnp_identity(adapter.identity),
            "vendor_id": int(adapter.vendor_id),
            "device_id": int(adapter.device_id),
            "driver_id": driver_id,
            "driver_version": driver_version,
            "luid": [int(adapter.luid_low), int(adapter.luid_high)],
            "dxgi_selector": int(adapter.primary_dxgi_index)
            if adapter.primary_dxgi_index >= 0
            else None,
            "cuda_selector": cuda_selector,
        }
    return {
        "host_id": platform.node() or "local-windows-host",
        "windows_build": f"{platform.system()} {platform.release()} {platform.version()}".strip(),
        "tool": {
            "path": tool_path,
            "version": version,
            "digest": digest,
        },
        "binding_revision": hw.BINDING_REVISION,
        "production_recipe_revision": hw.PRODUCTION_RECIPE_REVISION,
        "adapters": adapters,
        "shared_domains": [],
    }


# ---------------------------------------------------------------------------
# Benchmark backend contract and real Windows backend
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TrialEncode:
    target_key: str
    target: hw.HardwareTarget
    box: str
    source_path: str
    output_path: str


@dataclass
class WorkerRun:
    target_key: str
    pid: Optional[int]
    selector: str
    binding_passed: bool
    diagnostic: str
    progress_samples: Tuple[Tuple[int, int], ...]
    finish_ms: Optional[int]
    outcome: str
    reason: str = ""
    output_path: str = ""


@dataclass
class RepeatRun:
    workers: List[WorkerRun]
    host_observations: Optional[dict] = None
    encoder_telemetry: Optional[dict] = None
    reason: str = ""


@dataclass
class ValidationOutcome:
    decode_passed: bool
    sound_proof_passed: bool
    decoded_pictures: Optional[int]
    reason: str = ""


@dataclass
class FixtureOutcome:
    ok: bool
    paths: Dict[str, str] = field(default_factory=dict)
    reason: str = ""
    failure_kind: str = ""


@dataclass
class CleanupOutcome:
    removed: int = 0
    leftovers: Tuple[str, ...] = ()
    errors: Tuple[str, ...] = ()


class BenchmarkBackend:
    """One disposable measurement backend. Deterministic tests replace this."""

    def prepare_fixture(
        self,
        work_dir: str,
        variants: Sequence[dict],
        limits: BenchmarkLimits,
        deadline: float,
        stop_event: Optional[threading.Event],
    ) -> FixtureOutcome:
        raise NotImplementedError

    def run_repeat(
        self,
        encodes: Sequence[TrialEncode],
        repeat_index: int,
        work_dir: str,
        limits: BenchmarkLimits,
        deadline: float,
        stop_event: Optional[threading.Event],
    ) -> RepeatRun:
        raise NotImplementedError

    def validate_worker(
        self,
        encode: TrialEncode,
        output_path: str,
        limits: BenchmarkLimits,
        deadline: float,
        stop_event: Optional[threading.Event],
    ) -> ValidationOutcome:
        raise NotImplementedError

    def release_files(self, paths: Sequence[str]) -> None:
        """Remove already-validated per-repeat outputs to cap live scratch."""
        return None

    def cleanup_owned(
        self, work_dir: str, owned_paths: Sequence[str]
    ) -> CleanupOutcome:
        raise NotImplementedError

    def shutdown_and_confirm(self) -> Tuple[bool, str]:
        return True, ""


def build_fixture_command(tool_path: str, variant: dict, output_path: str) -> List[str]:
    duration = FIXTURE_SECONDS
    # FFmpeg 9.0 testsrc2 has no seed option and gradients only becomes
    # reproducible when its colours are explicit.  Compose a moving seeded
    # gradient (changes in brightness/colour) with testsrc2's moving fine
    # detail, using fixed bitexact encoding options so every run generates
    # the same fixture.
    video_source = (
        f"gradients=size={variant['width']}x{variant['height']}"
        f":rate={variant['picture_rate']}:duration={duration}"
        f":seed={FIXTURE_SEED}:speed=0.05"
        ":c0=0x112233:c1=0xcc8844:c2=0x44aaee:c3=0xaa2288"
        ":nb_colors=4[bg];"
        f"testsrc2=size={variant['width']}x{variant['height']}"
        f":rate={variant['picture_rate']}:duration={duration}[fg];"
        "[bg][fg]blend=all_mode=overlay:all_opacity=0.5"
    )
    audio_source = (
        f"sine=frequency=440:sample_rate={variant['sound_sample_rate']}"
        f":duration={duration}"
    )
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "error",
        "-y",
        "-f", "lavfi",
        "-i", video_source,
        "-f", "lavfi",
        "-i", audio_source,
        "-map", "0:v:0",
        "-map", "1:a:0",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "18",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "192k",
        "-ar", str(variant["sound_sample_rate"]),
        "-ac", str(variant["sound_channels"]),
        "-frames:v", str(variant["picture_count"]),
        "-fflags", "+bitexact",
        "-flags:v", "+bitexact",
        "-flags:a", "+bitexact",
        output_path,
    ]


def build_measurement_encode_command(
    tool_path: str,
    encode: TrialEncode,
    limits: BenchmarkLimits,
) -> List[str]:
    """Instantiate the proved production normalize template for one trial."""
    box_shape = _box_shape(encode.box)
    command = clip_normalizer.build_normalize_command(
        encode.source_path,
        encode.output_path,
        clip_normalizer.CAPABILITY_CREATION_TIME,
        tool_path=tool_path,
        hardware_target=encode.target,
        box=box_shape,
    )
    # Keep the exact production recipe while adding measurement diagnostics
    # and an outer output-size guard before the output path.
    for index, token in enumerate(command):
        if token == "-v" and index + 1 < len(command):
            command[index + 1] = "verbose"
            break
    command = (
        command[:-1]
        + [
            "-nostats",
            "-progress", "pipe:1",
            "-fs", str(limits.per_artifact_bytes),
            command[-1],
        ]
    )
    return command


def build_stream_probe_command(tool_path: str, path: str) -> List[str]:
    return [
        cleanup_engine.resolve_ffprobe_path(tool_path),
        "-v", "error",
        "-show_entries",
        "stream=codec_type,codec_name,width,height,sample_rate,channels",
        "-of", "json",
        path,
    ]


def build_sound_level_command(tool_path: str, path: str) -> List[str]:
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "info",
        "-nostats",
        "-i", path,
        "-map", "0:a:0",
        "-vn",
        "-af", "volumedetect",
        "-f", "null",
        "-",
    ]


class WindowsBenchmarkBackend(BenchmarkBackend):
    """Real disposable FFmpeg benchmark using owned kill-on-close children."""

    def __init__(self, tool_path: str, limits: BenchmarkLimits):
        self.tool_path = tool_path
        self.limits = limits
        from .tool_supervisor import ToolSupervisor

        self._supervisor = ToolSupervisor()
        self._owned: Dict[str, str] = {}
        self._diagnostics: Dict[str, str] = {}
        self._work_dir_abs = ""
        self._lock = threading.Lock()

    def _run_bounded(self, command: Sequence[str], timeout: float) -> hw.CommandOutcome:
        return hw.run_command(command, timeout=timeout, spawn=self._supervisor.spawn)

    def prepare_fixture(
        self,
        work_dir: str,
        variants: Sequence[dict],
        limits: BenchmarkLimits,
        deadline: float,
        stop_event: Optional[threading.Event],
    ) -> FixtureOutcome:
        paths: Dict[str, str] = {}
        self._work_dir_abs = os.path.abspath(work_dir)
        for variant in variants:
            if stop_event is not None and stop_event.is_set():
                return FixtureOutcome(False, paths, "fixture generation was stopped", "stopped")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return FixtureOutcome(False, paths, "overall benchmark time budget reached", "timeout")
            output_path = os.path.join(work_dir, f"fixture-{variant['name']}.mp4")
            command = build_fixture_command(self.tool_path, variant, output_path)
            outcome = self._run_bounded(command, timeout=min(300.0, remaining))
            if outcome.timed_out:
                return FixtureOutcome(False, paths, "fixture generation timed out", "timeout")
            if outcome.start_error or outcome.return_code != 0:
                detail = hw._last_error_line(outcome.output)
                return FixtureOutcome(
                    False, paths, f"fixture generation failed: {detail}", "tool"
                )
            try:
                size = os.path.getsize(output_path)
            except OSError as error:
                return FixtureOutcome(False, paths, f"fixture output missing: {error}", "disk")
            if size <= 0:
                return FixtureOutcome(False, paths, "fixture generation wrote no output", "tool")
            if size >= limits.per_artifact_bytes:
                return FixtureOutcome(False, paths, "fixture output reached the output cap", "disk")
            paths[variant["name"]] = output_path
            with self._lock:
                self._owned[output_path] = output_path
        return FixtureOutcome(True, paths)

    def run_repeat(
        self,
        encodes: Sequence[TrialEncode],
        repeat_index: int,
        work_dir: str,
        limits: BenchmarkLimits,
        deadline: float,
        stop_event: Optional[threading.Event],
    ) -> RepeatRun:
        import subprocess

        release_deadline = min(deadline, time.monotonic() + limits.encode_seconds)
        processes: Dict[str, Any] = {}
        readers: Dict[str, threading.Thread] = {}
        diagnostics: Dict[str, bytearray] = {}
        latest_frames: Dict[str, int] = {}
        finished_ms: Dict[str, Optional[int]] = {}
        progress: Dict[str, List[Tuple[int, int]]] = {}
        start_error: Dict[str, str] = {}
        lock = threading.Lock()
        release_monotonic = time.monotonic()

        for encode in encodes:
            output_path = encode.output_path
            os.makedirs(os.path.dirname(output_path), exist_ok=True)
            with self._lock:
                self._owned[output_path] = output_path
            command = build_measurement_encode_command(self.tool_path, encode, limits)
            latest_frames[encode.target_key + "|" + output_path] = 0
            progress[encode.target_key + "|" + output_path] = []
            diagnostics[encode.target_key + "|" + output_path] = bytearray()
            try:
                process = self._supervisor.spawn(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                )
            except OSError as error:
                start_error[encode.target_key + "|" + output_path] = str(error)
                continue
            processes[encode.target_key + "|" + output_path] = process
            buffer = diagnostics[encode.target_key + "|" + output_path]

            def drain(stream, key, buffer):
                try:
                    while True:
                        chunk = stream.readline()
                        if not chunk:
                            break
                        if isinstance(chunk, bytes):
                            text = chunk.decode("utf-8", "replace")
                        else:
                            text = str(chunk)
                        encoded = text.encode("utf-8", "replace")
                        with lock:
                            room = limits.diagnostic_bytes - len(buffer)
                            if room > 0:
                                buffer.extend(encoded[:room])
                        match = re.search(r"\bframe=\s*(\d+)", text)
                        if match:
                            with lock:
                                latest_frames[key] = int(match.group(1))
                except Exception:
                    return
                finally:
                    try:
                        stream.close()
                    except Exception:
                        pass

            reader = threading.Thread(
                target=drain,
                args=(process.stdout, encode.target_key + "|" + output_path, buffer),
                daemon=True,
            )
            reader.start()
            readers[encode.target_key + "|" + output_path] = reader

        release_monotonic = time.monotonic()
        with lock:
            for key in list(progress):
                progress[key].append((0, latest_frames.get(key, 0)))
        next_sample_ms = 250
        while True:
            now = time.monotonic()
            elapsed_ms = int((now - release_monotonic) * 1000)
            active_keys = []
            for key, process in processes.items():
                if process.poll() is None:
                    active_keys.append(key)
                elif key not in finished_ms:
                    finished_ms[key] = elapsed_ms
            if elapsed_ms >= next_sample_ms:
                with lock:
                    for key in active_keys:
                        progress[key].append(
                            (next_sample_ms, latest_frames.get(key, 0))
                        )
                next_sample_ms += 250
            all_done = len(active_keys) == 0
            if all_done:
                with lock:
                    for key in list(progress):
                        final_ms = finished_ms.get(key, elapsed_ms)
                        if progress[key] and progress[key][-1][0] < final_ms:
                            progress[key].append(
                                (final_ms, latest_frames.get(key, 0))
                            )
                break
            if stop_event is not None and stop_event.is_set():
                for process in processes.values():
                    try:
                        process.kill()
                    except Exception:
                        pass
                break
            if now >= release_deadline:
                for process in processes.values():
                    try:
                        process.kill()
                    except Exception:
                        pass
                break
            time.sleep(min(0.25, max(0.01, release_deadline - now)))

        # Wait briefly for reaped exits and drained diagnostics.
        for key, process in processes.items():
            try:
                process.wait(timeout=2.0)
            except Exception:
                pass
            if key not in finished_ms:
                finished_ms[key] = int((time.monotonic() - release_monotonic) * 1000)
        for reader in readers.values():
            reader.join(timeout=2.0)
        timed_out_repeat = time.monotonic() >= release_deadline
        workers: List[WorkerRun] = []
        for encode in encodes:
            key = encode.target_key + "|" + encode.output_path
            diagnostic = bytes(diagnostics.get(key, b"")).decode("utf-8", "replace")
            process = processes.get(key)
            pid = getattr(process, "pid", None)
            if key in start_error:
                workers.append(
                    WorkerRun(
                        target_key=encode.target_key,
                        pid=None,
                        selector=encode.target.binding.selector,
                        binding_passed=False,
                        diagnostic=diagnostic,
                        progress_samples=tuple(progress.get(key, [])),
                        finish_ms=None,
                        outcome="start_error",
                        reason=start_error[key],
                        output_path=encode.output_path,
                    )
                )
                continue
            return_code = None
            if process is not None:
                try:
                    return_code = process.poll()
                except Exception:
                    return_code = None
            diagnostic_busy = hw.busy_diagnosis(diagnostic)
            candidate = hw.HardwareCandidate(
                adapter=encode.target.adapter,
                encoder=encode.target.encoder,
                backend=encode.target.backend,
                binding=encode.target.binding,
            )
            binding_ok = (
                hw.binding_problem(candidate, diagnostic) is None
                if return_code == 0
                else False
            )
            outcome = "completed"
            reason = ""
            if stop_event is not None and stop_event.is_set():
                outcome = "aborted"
                reason = "benchmark stopped"
            elif return_code is None:
                outcome = "timed_out"
                reason = "encode repeat exceeded the wall-time bound"
            elif return_code != 0:
                if diagnostic_busy:
                    outcome = "busy"
                    reason = "encoder reported a busy/contended adapter"
                else:
                    outcome = "failed"
                    reason = f"encode failed with status {return_code}"
            elif timed_out_repeat and key not in finished_ms:
                outcome = "timed_out"
                reason = "encode repeat exceeded the wall-time bound"
            elif not binding_ok:
                outcome = "failed"
                reason = "explicit adapter binding was not proved"
            else:
                try:
                    size = os.path.getsize(encode.output_path)
                except OSError:
                    size = 0
                if size <= 0 or size >= self.limits.per_artifact_bytes:
                    outcome = "failed"
                    reason = "output was missing, empty or reached the output cap"
            workers.append(
                WorkerRun(
                    target_key=encode.target_key,
                    pid=pid,
                    selector=encode.target.binding.selector,
                    binding_passed=binding_ok,
                    diagnostic=diagnostic,
                    progress_samples=tuple(progress.get(key, [])),
                    finish_ms=finished_ms.get(key) if outcome == "completed" else None,
                    outcome=outcome,
                    reason=reason,
                    output_path=encode.output_path,
                )
            )
        host = self._host_observations()
        telemetry_note = "vendor encoder telemetry was unavailable on this host"
        return RepeatRun(
            workers=workers,
            host_observations=host,
            encoder_telemetry=None,
            reason=telemetry_note,
        )

    def _host_observations(self) -> dict:
        observations: Dict[str, Any] = {
            "cpu_percent": None,
            "memory_used_bytes": None,
            "memory_total_bytes": None,
            "disk_free_bytes": None,
            "foreign_load": None,
        }
        try:
            import psutil

            observations["cpu_percent"] = float(psutil.cpu_percent(interval=None))
            memory = psutil.virtual_memory()
            observations["memory_used_bytes"] = int(memory.used)
            observations["memory_total_bytes"] = int(memory.total)
        except Exception:
            pass
        try:
            import shutil

            observations["disk_free_bytes"] = int(
                shutil.disk_usage(tempfile.gettempdir()).free
            )
        except Exception:
            pass
        return observations

    def validate_worker(
        self,
        encode: TrialEncode,
        output_path: str,
        limits: BenchmarkLimits,
        deadline: float,
        stop_event: Optional[threading.Event],
    ) -> ValidationOutcome:
        remaining = max(1.0, deadline - time.monotonic())
        timeout = min(limits.validate_seconds, remaining)
        picture_cmd = hw.build_picture_decode_command(self.tool_path, output_path)
        picture = self._run_bounded(picture_cmd, timeout=timeout)
        if picture.timed_out or picture.return_code != 0 or not picture.feed_complete:
            return ValidationOutcome(False, False, None, "picture decode did not pass cleanly")
        frames, _us = hw._progress_values(picture.output)
        if frames != FIXTURE_PICTURE_COUNT:
            return ValidationOutcome(
                False,
                False,
                frames,
                f"decoded picture count {frames} was not {FIXTURE_PICTURE_COUNT}",
            )
        sound_cmd = hw.build_sound_decode_command(self.tool_path, output_path)
        sound = self._run_bounded(sound_cmd, timeout=timeout)
        if sound.timed_out or sound.return_code != 0 or not sound.feed_complete:
            return ValidationOutcome(True, False, frames, "sound decode did not pass cleanly")
        _sound_frames, sound_us = hw._progress_values(sound.output)
        if not sound_us or sound_us <= 0:
            return ValidationOutcome(True, False, frames, "decoded sound was missing")
        level = self._run_bounded(
            build_sound_level_command(self.tool_path, output_path), timeout=timeout
        )
        max_volume = None
        match = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", level.output)
        if match:
            max_volume = float(match.group(1))
        if max_volume is None or max_volume <= -91.0:
            return ValidationOutcome(
                True, False, frames, "decoded sound was silent or level could not be proved"
            )
        stream_cmd = build_stream_probe_command(self.tool_path, output_path)
        stream_outcome = self._run_bounded(stream_cmd, timeout=timeout)
        if stream_outcome.return_code != 0:
            return ValidationOutcome(False, False, frames, "stream identity probe failed")
        try:
            streams = json.loads(stream_outcome.output).get("streams", [])
        except Exception:
            return ValidationOutcome(False, False, frames, "stream identity probe was malformed")
        video_stream = next(
            (item for item in streams if item.get("codec_type") == "video"), None
        )
        audio_stream = next(
            (item for item in streams if item.get("codec_type") == "audio"), None
        )
        expected_video_codec = (
            "hevc" if encode.target.encoder.family == clip_normalizer.FAMILY_H265 else "h264"
        )
        expected_box = _box_shape(encode.box)
        if (
            video_stream is None
            or video_stream.get("codec_name") != expected_video_codec
            or int(video_stream.get("width", 0)) != expected_box.width
            or int(video_stream.get("height", 0)) != expected_box.height
        ):
            return ValidationOutcome(
                False, False, frames, "encoded picture codec or Day Box did not match the recipe"
            )
        if (
            audio_stream is None
            or audio_stream.get("codec_name") != clip_normalizer.TARGET_AUDIO_CODEC
            or int(audio_stream.get("sample_rate", 0)) != clip_normalizer.TARGET_AUDIO_SAMPLE_RATE
            or int(audio_stream.get("channels", 0)) != clip_normalizer.TARGET_AUDIO_CHANNELS
        ):
            return ValidationOutcome(
                True, False, frames, "encoded sound codec or layout did not match the recipe"
            )
        # Existing Windows re-timed sound-end proof against the known converted
        # picture end.  The fixture's admitted native and converted picture
        # counts are both 6,000 over a 200-second span.
        from fractions import Fraction

        context = cleanup_checks.ExactProofContext(
            route=cleanup_checks.EXACT_ROUTE_RETIMED,
            decoded_picture_count=frames,
            decoded_picture_seconds=Fraction(frames, FIXTURE_PICTURE_RATE),
            decoded_sound_seconds=Fraction(sound_us, 1_000_000),
            accepted_picture_count=FIXTURE_PICTURE_COUNT,
            original_native_count=FIXTURE_PICTURE_COUNT,
            original_converted_count=FIXTURE_PICTURE_COUNT,
            original_coverage_seconds=Fraction(FIXTURE_SECONDS),
            sound_kept=True,
        )
        exact = cleanup_checks.read_exact_endpoints(
            self.tool_path, output_path, context=context
        )
        ok, reason, _note = cleanup_checks.judge_exact_sound_end(exact)
        if not ok:
            return ValidationOutcome(True, False, frames, reason)
        return ValidationOutcome(True, True, frames, "")

    def release_files(self, paths: Sequence[str]) -> None:
        if not self._work_dir_abs:
            return
        work_abs = self._work_dir_abs
        for path in paths:
            absolute = os.path.abspath(path)
            try:
                if os.path.commonpath([work_abs, absolute]) != work_abs:
                    # The work directory lives below the OS temp root; an
                    # output outside it is never removed here.
                    continue
            except ValueError:
                continue
            try:
                if os.path.isfile(absolute):
                    os.unlink(absolute)
                with self._lock:
                    self._owned.pop(absolute, None)
            except OSError:
                pass

    def cleanup_owned(
        self, work_dir: str, owned_paths: Sequence[str]
    ) -> CleanupOutcome:
        removed = 0
        leftovers: List[str] = []
        errors: List[str] = []
        work_abs = os.path.abspath(work_dir)
        with self._lock:
            manifest = set(owned_paths) | set(self._owned)
        for path in sorted(manifest):
            absolute = os.path.abspath(path)
            try:
                if os.path.commonpath([work_abs, absolute]) != work_abs:
                    errors.append(f"refused to remove non-owned path '{path}'")
                    continue
            except ValueError:
                errors.append(f"refused to remove non-owned path '{path}'")
                continue
            if os.path.exists(absolute):
                try:
                    os.unlink(absolute)
                    removed += 1
                except OSError as error:
                    leftovers.append(absolute)
                    errors.append(f"could not remove {absolute}: {error}")
        try:
            if os.path.isdir(work_dir):
                remaining = [entry for entry in os.listdir(work_dir)]
                if remaining:
                    for entry in remaining:
                        full = os.path.join(work_dir, entry)
                        if full not in leftovers:
                            leftovers.append(full)
                else:
                    os.rmdir(work_dir)
        except OSError as error:
            errors.append(f"could not finish scratch cleanup: {error}")
        return CleanupOutcome(removed, tuple(leftovers), tuple(errors))

    def shutdown_and_confirm(self) -> Tuple[bool, str]:
        return self._supervisor.shutdown_and_confirm()


def default_backend_factory(tool_path: str, limits: BenchmarkLimits) -> BenchmarkBackend:
    return WindowsBenchmarkBackend(tool_path, limits)


# ---------------------------------------------------------------------------
# Repeat evaluation helpers
# ---------------------------------------------------------------------------

def _compact_diagnostic(raw: str) -> str:
    encoded = str(raw or "").encode("utf-8", "replace")
    digest = hashlib.sha256(encoded).hexdigest()
    lines = [line.strip() for line in str(raw or "").splitlines() if line.strip()]
    chosen: List[str] = []
    for line in lines[:2]:
        chosen.append(line[:240])
    if len(lines) > 4:
        chosen.append("...")
    for line in lines[-3:]:
        if line not in chosen:
            chosen.append(line[:240])
    text = f"sha256:{digest}\n" + "\n".join(chosen)
    return text[:EVIDENCE_DIAGNOSTIC_CHARS]


def _overlap_and_window(
    workers: Sequence[WorkerRun], limits: BenchmarkLimits
) -> Tuple[bool, Optional[int], Optional[int], Dict[int, int], str]:
    if not workers:
        return False, None, None, {}, "no workers were released"
    starts: List[int] = []
    ends: List[int] = []
    positive_counts: List[int] = []
    samples_by_worker: List[List[Tuple[int, int]]] = []
    for worker in workers:
        samples = sorted(worker.progress_samples)
        samples_by_worker.append(samples)
        positive = [ms for ms, frames in samples if frames > 0]
        if not positive:
            return False, None, None, {}, "a child never advanced pictures"
        starts.append(min(positive))
        ends.append(samples[-1][0])
        count = 0
        for previous, current in zip(samples, samples[1:]):
            if current[1] > previous[1]:
                count += 1
        positive_counts.append(count)
    common_start = max(starts)
    common_end = min(ends)
    span = common_end - common_start
    window_start = common_start
    window_ms = max(0, span)
    if span < limits.min_overlap_ms:
        return (
            False,
            window_start,
            window_ms,
            {},
            f"common overlapping progress lasted only {span} ms, below "
            f"{limits.min_overlap_ms} ms",
        )
    for index, samples in enumerate(samples_by_worker):
        counted = 0
        for previous, current in zip(samples, samples[1:]):
            if previous[0] < common_start:
                continue
            if current[0] > common_end:
                break
            if current[1] > previous[1]:
                counted += 1
        if counted < limits.min_positive_intervals:
            return (
                False,
                window_start,
                window_ms,
                {},
                "a child did not make positive picture progress in at least "
                f"{limits.min_positive_intervals} common-second intervals",
            )

    def frames_at(samples: Sequence[Tuple[int, int]], moment: int) -> int:
        value = 0
        for ms, frames in samples:
            if ms <= moment:
                value = frames
            else:
                break
        return value

    window_pictures: Dict[int, int] = {}
    for index, samples in enumerate(samples_by_worker):
        start_frames = frames_at(samples, common_start)
        end_frames = frames_at(samples, common_end)
        if end_frames <= start_frames:
            return (
                False,
                window_start,
                window_ms,
                {},
                "a child made no verified window progress after all children had started",
            )
        window_pictures[index] = end_frames - start_frames
    return True, window_start, window_ms, window_pictures, ""


def _repeat_evidence_record(
    repeat: RepeatRun,
    workers_evidence: List[dict],
    *,
    window_start_ms: Optional[int],
    window_ms: Optional[int],
    host_observations: Optional[dict],
    encoder_telemetry: Optional[dict],
) -> dict:
    return {
        "window_start_ms": window_start_ms,
        "window_ms": window_ms,
        "workers": workers_evidence,
        "host_observations": host_observations,
        "encoder_telemetry": encoder_telemetry,
    }


def _execute_repeat(
    *,
    row: PlannedRow,
    row_index: int,
    repeat_index: int,
    plan: MeasurementPlan,
    fixture_paths: Dict[str, str],
    work_dir: str,
    backend: BenchmarkBackend,
    limits: BenchmarkLimits,
    deadline: float,
    stop_event: Optional[threading.Event],
) -> Tuple[str, str, Optional[dict]]:
    encodes: List[TrialEncode] = []
    encode_index = 0
    for key, count in row.vector:
        target = plan.ready_targets[key]
        box = cp.split_target_key(key)[2]
        if box not in fixture_paths:
            raise MeasurementHold(f"fixture variant '{box}' was not generated")
        for _ in range(count):
            output_path = os.path.join(
                work_dir, f"row{row_index}-repeat{repeat_index}-encode{encode_index}.mp4"
            )
            encode_index += 1
            encodes.append(
                TrialEncode(
                    target_key=key,
                    target=target,
                    box=box,
                    source_path=fixture_paths[box],
                    output_path=output_path,
                )
            )
    if len(encodes) > limits.max_children:
        return (
            "failed",
            f"row requests {len(encodes)} children, above the "
            f"{limits.max_children}-child ceiling",
            None,
        )
    try:
        repeat_run = backend.run_repeat(
            encodes, repeat_index, work_dir, limits, deadline, stop_event
        )
    except Exception as error:
        return "failed", f"benchmark child execution failed: {error}", None

    workers_by_key: Dict[str, List[WorkerRun]] = {}
    for worker in repeat_run.workers:
        workers_by_key.setdefault(worker.target_key, []).append(worker)

    reasons: List[str] = []
    verdict = "passed"
    if stop_event is not None and stop_event.is_set():
        verdict = "aborted"
        reasons.append("benchmark stopped")
    outcomes = [worker.outcome for worker in repeat_run.workers]
    if any(outcome == "busy" for outcome in outcomes):
        verdict = "busy"
        reasons.append(next((w.reason for w in repeat_run.workers if w.outcome == "busy"), "encoder busy"))
    elif any(outcome == "timed_out" for outcome in outcomes):
        verdict = "timed_out"
        reasons.append(next((w.reason for w in repeat_run.workers if w.outcome == "timed_out"), "encode repeat timed out"))
    elif any(outcome == "aborted" for outcome in outcomes):
        verdict = "aborted"
        reasons.append(next((w.reason for w in repeat_run.workers if w.outcome == "aborted"), "benchmark stopped"))
    elif any(outcome in ("failed", "start_error") for outcome in outcomes):
        verdict = "failed"
        for worker in repeat_run.workers:
            if worker.outcome in ("failed", "start_error"):
                reasons.append(worker.reason or f"child outcome {worker.outcome}")
    elif any(not worker.binding_passed for worker in repeat_run.workers):
        verdict = "failed"
        reasons.append("explicit adapter binding was not proved for every child")
    elif len(repeat_run.workers) != len(encodes):
        verdict = "failed"
        reasons.append("not every requested child ran")

    overlap_ok = False
    window_start = None
    window_ms = None
    window_pictures: Dict[int, int] = {}
    if verdict == "passed":
        overlap_ok, window_start, window_ms, window_pictures, overlap_reason = _overlap_and_window(
            repeat_run.workers, limits
        )
        if not overlap_ok:
            verdict = "failed"
            reasons.append(overlap_reason)

    validation_by_index: Dict[int, ValidationOutcome] = {}
    if verdict == "passed":
        for worker in repeat_run.workers:
            if stop_event is not None and stop_event.is_set():
                verdict = "aborted"
                reasons.append("benchmark stopped")
                break
            encode = next(
                (item for item in encodes if item.output_path == worker.output_path),
                None,
            )
            if encode is None:
                verdict = "failed"
                reasons.append("a child output was not in the owned manifest")
                break
            try:
                validation = backend.validate_worker(
                    encode, worker.output_path, limits, deadline, stop_event
                )
            except Exception as error:
                validation = ValidationOutcome(False, False, None, f"validation failed: {error}")
            validation_by_index[id(worker)] = validation
            if not validation.decode_passed or not validation.sound_proof_passed:
                verdict = "failed"
                reasons.append(validation.reason or "independent output proof failed")
                break

    workers_evidence: List[dict] = []
    for index, worker in enumerate(repeat_run.workers):
        validation = validation_by_index.get(id(worker))
        # Window pictures are indexed by the original worker order.
        try:
            original_index = next(
                i for i, item in enumerate(repeat_run.workers) if item is worker
            )
        except StopIteration:
            original_index = index
        if verdict == "passed":
            decoded_pictures = validation.decoded_pictures if validation else None
            decode_passed = bool(validation and validation.decode_passed)
            sound_passed = bool(validation and validation.sound_proof_passed)
            window_picture_count = window_pictures.get(original_index)
            outcome = "completed"
            finish_ms = worker.finish_ms
        else:
            decoded_pictures = validation.decoded_pictures if validation else None
            decode_passed = validation.decode_passed if validation else None
            sound_passed = validation.sound_proof_passed if validation else None
            if worker.outcome == "completed" and verdict in ("failed", "aborted"):
                outcome = "aborted" if verdict == "aborted" else "failed"
            else:
                outcome = worker.outcome
            window_picture_count = None
            finish_ms = worker.finish_ms
        workers_evidence.append(
            {
                "target_key": worker.target_key,
                "pid": worker.pid,
                "selector": worker.selector,
                "binding_passed": bool(worker.binding_passed),
                "diagnostic": _compact_diagnostic(worker.diagnostic),
                "progress_samples": [
                    [int(ms), int(frames)] for ms, frames in worker.progress_samples
                ],
                "window_pictures": window_picture_count,
                "decoded_pictures": decoded_pictures,
                "sound_proof_passed": sound_passed,
                "decode_passed": decode_passed,
                "finish_ms": finish_ms,
                "outcome": outcome,
            }
        )
    host_observations = repeat_run.host_observations
    encoder_telemetry = repeat_run.encoder_telemetry
    reason = "; ".join(dict.fromkeys(item for item in reasons if item))
    if verdict == "passed" and repeat_run.reason:
        reason = repeat_run.reason
    record = _repeat_evidence_record(
        repeat_run,
        workers_evidence,
        window_start_ms=window_start,
        window_ms=window_ms,
        host_observations=host_observations,
        encoder_telemetry=encoder_telemetry,
    )
    try:
        backend.release_files([encode.output_path for encode in encodes])
    except Exception:
        pass
    return verdict, reason, record


# ---------------------------------------------------------------------------
# Recommendation and throughput
# ---------------------------------------------------------------------------

def _median_solo_stats(evidence: dict) -> Tuple[Dict[str, float], Dict[str, float]]:
    solo_fps: Dict[str, List[float]] = {}
    solo_finish: Dict[str, List[float]] = {}
    for trial in evidence["trials"]:
        if trial["phase"] != "baseline" or trial["verdict"] != "passed":
            continue
        key = next(iter(trial["vector"]))
        for repeat in trial["repeats"]:
            window_ms = repeat.get("window_ms")
            if not window_ms:
                continue
            for worker in repeat["workers"]:
                if worker["target_key"] != key:
                    continue
                pictures = worker.get("window_pictures")
                finish = worker.get("finish_ms")
                if pictures is None or finish is None:
                    continue
                solo_fps.setdefault(key, []).append(float(pictures) / (float(window_ms) / 1000.0))
                solo_finish.setdefault(key, []).append(float(finish))
    return (
        {key: statistics.median(values) for key, values in solo_fps.items()},
        {key: statistics.median(values) for key, values in solo_finish.items()},
    )


def _row_throughput(trial: dict, solo_fps: Dict[str, float]) -> Tuple[List[float], List[float], List[float]]:
    aggregate_scores: List[float] = []
    normalized_scores: List[float] = []
    raw_fps: List[float] = []
    for repeat in trial.get("repeats", []):
        window_ms = repeat.get("window_ms")
        if not window_ms:
            continue
        seconds = float(window_ms) / 1000.0
        if seconds <= 0:
            continue
        aggregate = 0.0
        normalized = 0.0
        for worker in repeat.get("workers", []):
            pictures = worker.get("window_pictures")
            if pictures is None:
                continue
            child_fps = float(pictures) / seconds
            aggregate += child_fps
            median = solo_fps.get(worker["target_key"])
            if median and median > 0:
                normalized += child_fps / median
        raw_fps.append(aggregate)
        normalized_scores.append(normalized)
        aggregate_scores.append(aggregate)
    return aggregate_scores, raw_fps, normalized_scores


def build_recommendation(evidence: dict, plan: MeasurementPlan) -> dict:
    solo_fps, solo_finish = _median_solo_stats(evidence)
    passed_trials = [
        (index, trial)
        for index, trial in enumerate(evidence["trials"])
        if trial["verdict"] == "passed"
    ]
    if not passed_trials:
        return {
            "vector": {},
            "normalized_score": None,
            "reason": "No tested vector passed two clean repeats with verified outputs; no capacity was recommended.",
        }
    candidates = []
    for index, trial in passed_trials:
        vector = {
            key: int(value) for key, value in trial["vector"].items()
        }
        if any(key not in solo_fps for key in vector):
            continue
        _agg, _raw, normalized_scores = _row_throughput(trial, solo_fps)
        if len(normalized_scores) < 2:
            continue
        score = min(normalized_scores)
        slower_finish: Dict[str, float] = {}
        for repeat in trial["repeats"]:
            for worker in repeat["workers"]:
                finish = worker.get("finish_ms")
                if finish is None:
                    continue
                key = worker["target_key"]
                slower_finish[key] = max(slower_finish.get(key, 0.0), float(finish))
        eligible = True
        for key, finish in slower_finish.items():
            median = solo_finish.get(key)
            if not median or finish > 5.0 * median:
                eligible = False
                break
        if not eligible or score <= 0:
            continue
        covered = len(
            {
                (key.split("/", 1)[0], key.split("/")[-1])
                for key in vector
            }
        )
        candidates.append(
            {
                "index": index,
                "trial": trial,
                "vector": vector,
                "score": score,
                "slots": sum(vector.values()),
                "covered": covered,
                "covers_all": set(plan.ready_targets).issubset(vector),
            }
        )
    if not candidates:
        return {
            "vector": {},
            "normalized_score": None,
            "reason": "Passing rows could not be ranked into an eligible recommendation; no capacity was recommended.",
        }
    covering = [item for item in candidates if item["covers_all"]]
    pool = covering or candidates
    best_score = max(item["score"] for item in pool)
    shortlist = [
        item for item in pool if item["score"] * 10.0 >= best_score * 9.0 - 1e-12
    ]
    shortlist.sort(
        key=lambda item: (
            item["slots"],
            -item["covered"],
            item["index"],
        )
    )
    chosen = shortlist[0]
    larger = [
        item
        for item in candidates
        if item["slots"] > chosen["slots"] and item["score"] >= chosen["score"] - 1e-12
    ]
    reason = (
        "Selected the smallest passing vector reaching at least 90% of the best "
        f"normalized score ({chosen['score']:.3f} of {best_score:.3f}). "
        "This means at least this measured vector under the tested conditions, "
        "not a machine or vendor maximum."
    )
    if larger:
        reason += " A larger passing choice is also recorded."
    return {
        "vector": chosen["vector"],
        "normalized_score": float(chosen["score"]),
        "reason": reason,
    }


# ---------------------------------------------------------------------------
# Evidence assembly and report
# ---------------------------------------------------------------------------

def _extend_environment_for_preserved(
    environment: dict,
    prior_evidence: Optional[dict],
    prior_requested: Optional[dict],
    current_evidence_targets: Dict[str, dict],
) -> Tuple[dict, Dict[str, dict]]:
    """Keep preserved requested rows schema-valid without granting capacity."""
    env = json.loads(json.dumps(environment))
    targets = json.loads(json.dumps(current_evidence_targets))
    if not prior_evidence or not prior_requested:
        return env, targets
    requested_targets = prior_requested.get("target_slots", {})
    requested_adapters = prior_requested.get("adapter_slots", {})
    old_targets = prior_evidence.get("targets", {})
    old_adapters = prior_evidence.get("environment", {}).get("adapters", {})
    for adapter in requested_adapters:
        if adapter not in env["adapters"] and adapter in old_adapters:
            env["adapters"][adapter] = json.loads(json.dumps(old_adapters[adapter]))
    for key in requested_targets:
        if key in targets:
            continue
        old = old_targets.get(key)
        if old is None:
            continue
        old_entry = json.loads(json.dumps(old))
        old_entry["readiness"] = "not_measured_in_refresh"
        old_entry["reason"] = (
            "preserved requested target was not part of this refresh; it is not "
            "covered by any new passing vector"
        )
        targets[key] = old_entry
        adapter = old_entry["adapter_key"]
        if adapter not in env["adapters"] and adapter in old_adapters:
            env["adapters"][adapter] = json.loads(json.dumps(old_adapters[adapter]))
    return env, targets


def _target_evidence_map(
    plan: MeasurementPlan,
    environment: dict,
    prior_evidence: Optional[dict],
    prior_requested: Optional[dict],
) -> Tuple[dict, Dict[str, dict]]:
    targets = {
        key: detail.evidence_dict()
        for key, detail in plan.target_details.items()
    }
    env, extended = _extend_environment_for_preserved(
        environment, prior_evidence, prior_requested, targets
    )
    return env, extended


def build_performance_report(
    evidence: dict,
    policy: dict,
    *,
    profile: str,
    paths: cp.ProfilePaths,
    evidence_path: str,
    evidence_digest: str,
    review_id: Optional[str],
    successful: bool,
    heading: str = "Ultra-parallel capacity measurement",
    include_measurement_footer: bool = True,
) -> List[str]:
    lines: List[str] = [heading, ""]
    environment = evidence["environment"]
    lines.append("Advertised / identified (inventory identity, not measured capacity):")
    for adapter_key, adapter in sorted(environment["adapters"].items()):
        lines.append(
            f"  {adapter_key}: PnP {adapter['pnp_id']}, driver "
            f"{adapter['driver_id'] or 'unknown'} {adapter['driver_version'] or ''}".rstrip()
        )
    if not environment["adapters"]:
        lines.append("  none")
    lines.append("")
    lines.append("Proved in a one-encode readiness check (serial, not simultaneous capacity):")
    for key, target in sorted(evidence["targets"].items()):
        line = f"  {key}: readiness={target['readiness']}"
        if target["reason"]:
            line += f" ({target['reason']})"
        lines.append(line)
    lines.append("")
    solo_fps, solo_finish = _median_solo_stats(evidence)
    lines.append("Measured together (all children released into a common window):")
    for trial in evidence["trials"]:
        vector_text = ", ".join(
            f"{key} x{count}" for key, count in sorted(trial["vector"].items())
        )
        line = f"  [{trial['phase']}] {vector_text}: {trial['verdict']}"
        if trial["reason"]:
            line += f" - {trial['reason']}"
        lines.append(line)
        if trial["verdict"] == "passed":
            agg, raw, normalized = _row_throughput(trial, solo_fps)
            if raw:
                lines.append(
                    "    aggregate verified pictures/s: "
                    + ", ".join(f"{value:.2f}" for value in raw)
                    + "; normalized score: "
                    + ", ".join(f"{value:.3f}" for value in normalized)
                )
            for repeat_index, repeat in enumerate(trial["repeats"]):
                per_child = []
                window_ms = repeat.get("window_ms") or 0
                seconds = window_ms / 1000.0 if window_ms else 0.0
                for worker in repeat["workers"]:
                    pictures = worker.get("window_pictures")
                    if pictures is not None and seconds > 0:
                        per_child.append(
                            f"{worker['target_key']}={pictures / seconds:.2f}/s "
                            f"finish={worker['finish_ms']}ms"
                        )
                if per_child:
                    lines.append(
                        f"    repeat {repeat_index + 1}: " + "; ".join(per_child)
                    )
    lines.append("")
    rec = evidence["recommendation"]
    lines.append("Recommended (suggestion only; not a machine maximum):")
    if rec["vector"]:
        lines.append(
            "  "
            + ", ".join(
                f"{key} x{count}" for key, count in sorted(rec["vector"].items())
            )
            + f"  normalized score={float(rec['normalized_score']):.3f}"
        )
        lines.append(f"  {rec['reason']}")
        omitted = [
            key
            for key in sorted(evidence["trial_ceiling"])
            if rec["vector"].get(key, 0) < evidence["trial_ceiling"][key]
        ]
        if omitted:
            lines.append(
                "  Targets omitted or not fully covered by this recommendation: "
                + ", ".join(omitted)
            )
        other_passing = []
        for trial in evidence["trials"]:
            if trial["verdict"] != "passed" or trial["vector"] == rec["vector"]:
                continue
            _agg, _raw, normalized = _row_throughput(trial, solo_fps)
            score = min(normalized) if normalized else 0.0
            other_passing.append(
                (
                    sum(trial["vector"].values()),
                    -score,
                    trial["vector"],
                )
            )
        other_passing.sort(key=lambda item: (item[0], item[1]))
        for slots, neg_score, vector in other_passing[:6]:
            lines.append(
                "  Other proved passing choice: "
                + ", ".join(
                    f"{key} x{count}" for key, count in sorted(vector.items())
                )
                + f" (slots={slots}, normalized score={-neg_score:.3f})"
            )
    else:
        lines.append("  none")
        lines.append(f"  {rec['reason']}")
    passed_max: Dict[str, int] = {}
    for trial in evidence.get("trials", []):
        if trial.get("verdict") != "passed":
            continue
        for key, count in trial.get("vector", {}).items():
            passed_max[key] = max(passed_max.get(key, 0), int(count))
    names = cp._adapter_display_names(evidence)
    summary_rows: List[str] = []
    for adapter_key in sorted(environment["adapters"]):
        per_box = []
        for box_name in cp.BOX_NAMES:
            values = [
                value
                for target, value in passed_max.items()
                if target.startswith(adapter_key + "/") and target.endswith("/" + box_name)
            ]
            if values:
                per_box.append((box_name, max(values)))
        if per_box:
            average = sum(value for _box, value in per_box) / len(per_box)
            label = names.get(adapter_key, adapter_key)
            detail = ", ".join(
                f"{cp.box_dimensions_text(box)}={value}" for box, value in per_box
            )
            summary_rows.append(
                f"  {label} [{adapter_key}]: {detail}; average={average:.1f} slot(s)"
            )
    if summary_rows:
        lines.append("")
        lines.append("Proved parallelism across Day Box recipes (average):")
        lines.extend(summary_rows)
    lines.append("")
    requested = policy["requested"]
    names = cp._adapter_display_names(evidence)
    lines.append(
        "Requested (operator-editable policy.json; total and per-adapter limits "
        "are calculated automatically):"
    )
    lines.append(
        f"  total slots: {requested['total_slots']} (calculated from the rows below)"
    )
    target_rows = requested.get("target_slots", {})
    if target_rows:
        for key, value in sorted(target_rows.items()):
            adapter, encoder, box = cp.split_target_key(key)
            label = names.get(adapter, adapter)
            lines.append(
                f"  {label} [{adapter}] / {encoder} / "
                f"{cp.box_dimensions_text(box)} output: {value} slot(s)"
            )
    else:
        lines.append("  none (all zero; this is a hold, not a processing grant)")
    problems = cp.policy_grant_problems(policy, evidence)
    if problems:
        lines.append("  Requested limits are not currently a valid positive grant:")
        for problem in problems:
            lines.append(f"    - {problem}")
        suggested = rec["vector"]
        if suggested:
            lines.append(
                "  Suggested alternative numbers from this measurement: total="
                f"{sum(suggested.values())}, targets="
                + ", ".join(f"{k}={v}" for k, v in sorted(suggested.items()))
            )
    lines.append("")
    lines.append("Coverage gaps:")
    gaps: List[str] = []
    target_adapters = {key.split("/", 1)[0] for key in evidence["targets"]}
    for adapter_key in sorted(environment["adapters"]):
        if adapter_key not in target_adapters:
            gaps.append(
                f"adapter {adapter_key}: identified but not selected/measured "
                "(beyond the first four ready adapters or no ready recipe)"
            )
    for adapter_key in sorted(target_adapters):
        for box in cp.BOX_NAMES:
            if not any(
                key.startswith(adapter_key + "/") and key.endswith("/" + box)
                for key in evidence["targets"]
            ):
                gaps.append(
                    f"{adapter_key}/{box}: no ready ordinary recipe covered"
                )
    for key, target in sorted(evidence["targets"].items()):
        if target["readiness"] != "ready":
            gaps.append(f"{key}: readiness failed ({target['reason']})")
        elif rec["vector"].get(key, 0) == 0:
            gaps.append(f"{key}: proved/ready but omitted by the suggested vector")
    for key, count in sorted(evidence["trial_ceiling"].items()):
        covered = rec["vector"].get(key, 0)
        if covered < count:
            gaps.append(
                f"{key}: recommended {covered} of the planned ceiling {count}"
            )
    if not gaps:
        gaps.append(
            "none beyond the tested boxes/recipes; untested boxes are not covered"
        )
    for gap in gaps:
        lines.append(f"  {gap}")
    lines.append("")
    lines.append(f"Capacity profile: {profile}")
    lines.append(f"Policy file: {paths.policy}")
    lines.append(f"Evidence file: {evidence_path}")
    if review_id:
        lines.append(f"Review ID: {review_id}")
    if include_measurement_footer:
        lines.append(
            "Measurement only: it does not approve the plan, inspect a Day Folder "
            "or process any recording. No Day Folder was checked. No cleanup started."
        )
    lines.append(
        "Measured labels above are separate from requested limits and from "
        "advertised/readiness information; no software video encoder was substituted."
    )
    if not successful:
        lines.append(
            "No passing measurement was published; any previous complete profile was left intact."
        )
    return lines


# ---------------------------------------------------------------------------
# Command action
# ---------------------------------------------------------------------------

def free_space_bytes(path: str) -> int:
    import shutil

    return int(shutil.disk_usage(path).free)


def _default_id_factory() -> str:
    return str(uuid.uuid4())


def _hold_lines(message: str) -> List[str]:
    return [
        "Ultra-parallel capacity measurement hold",
        message,
        "No Day Folder was checked. No cleanup started. No capacity was granted.",
    ]


def _recompute_row_verdicts_for_recommendation(
    evidence: dict, plan: MeasurementPlan
) -> None:
    evidence["recommendation"] = build_recommendation(evidence, plan)


def run_capacity_measurement(
    request: Any,
    *,
    emit: Callable[[str], None] = print,
    discover: Optional[Callable[[], hw.RawInventory]] = None,
    readiness_resolver: Optional[Callable[..., ReadyResolution]] = None,
    environment_reader: Optional[Callable[..., dict]] = None,
    backend_factory: Optional[Callable[[str, BenchmarkLimits], BenchmarkBackend]] = None,
    token_factory: Optional[Callable[[], Any]] = None,
    lock_factory: Optional[Callable[[cp.ProfilePaths], Any]] = None,
    free_space: Optional[Callable[[str], int]] = None,
    now_utc: Optional[Callable[[], _dt.datetime]] = None,
    id_factory: Optional[Callable[[], str]] = None,
    limits: Optional[BenchmarkLimits] = None,
    scratch_root: Optional[str] = None,
    tool_path: Optional[str] = None,
    stop_event: Optional[threading.Event] = None,
) -> int:
    """Measure disposable encodes and publish an evidence-backed proposal."""
    limits = limits or BenchmarkLimits()
    profile = request.profile or "default"
    try:
        paths = cp.profile_paths(profile)
    except cp.CapacityProfileError as error:
        emit(f"Ultra-parallel capacity measurement: {error}")
        return EXIT_MALFORMED

    token_factory = token_factory or cp.RunToken
    lock_factory = lock_factory or cp.ProfileLock
    free_space = free_space or free_space_bytes
    now_utc = now_utc or default_now_utc
    id_factory = id_factory or _default_id_factory
    discover = discover or hw.discover_inventory
    readiness_resolver = readiness_resolver or resolve_ready_targets
    environment_reader = environment_reader or collect_environment
    backend_factory = backend_factory or default_backend_factory
    tool_path = tool_path or clip_normalizer.DEFAULT_VIDEO_TOOL
    stop_event = stop_event or threading.Event()

    token = None
    try:
        token = token_factory()
        token.acquire()
    except cp.CapacityTokenBusy as error:
        emit("Ultra-parallel capacity measurement: run token held")
        emit(
            f"{error} Wait for that run to finish before measuring capacity. "
            "No Day Folder was checked. No cleanup started."
        )
        return EXIT_HOLD
    except cp.CapacityHoldError as error:
        emit("Ultra-parallel capacity measurement: run token unavailable")
        emit(
            f"{error} No Day Folder was checked. No cleanup started. No "
            "capacity was granted."
        )
        return EXIT_HOLD

    profile_lock = None
    backend: Optional[BenchmarkBackend] = None
    children_confirmed = True
    work_dir: Optional[str] = None
    owned_paths: List[str] = []
    cleanup_outcome: Optional[CleanupOutcome] = None
    try:
        try:
            profile_lock = lock_factory(paths)
            profile_lock.acquire()
        except cp.CapacityHoldError as error:
            for line in _hold_lines(f"{error} No profile was written."):
                emit(line)
            return EXIT_HOLD

        try:
            existing = cp.load_validated_policy(paths)
        except cp.CapacityFormatError as error:
            emit("Ultra-parallel capacity measurement: malformed managed profile")
            emit(
                f"{error}. The previous complete profile was left intact and no "
                "measurement ran. No Day Folder was checked."
            )
            return EXIT_MALFORMED

        try:
            inventory = discover()
        except Exception as error:
            for line in _hold_lines(
                f"Hardware discovery failed: {error}. No trustworthy measurement "
                "can be made."
            ):
                emit(line)
            return EXIT_HOLD
        if not isinstance(inventory, hw.RawInventory):
            for line in _hold_lines("Hardware discovery returned no usable inventory."):
                emit(line)
            return EXIT_HOLD
        if inventory.problems:
            for line in _hold_lines(
                "Hardware discovery was incomplete: " + "; ".join(inventory.problems)
            ):
                emit(line)
            return EXIT_HOLD
        hardware_plan = hw.plan_candidates(inventory)
        try:
            resolution = readiness_resolver(
                inventory, hardware_plan, tool_path, limits
            )
        except cp.CapacityHoldError as error:
            for line in _hold_lines(str(error)):
                emit(line)
            return EXIT_HOLD
        except Exception as error:
            for line in _hold_lines(
                f"Serial readiness probing failed: {error}. No benchmark ran."
            ):
                emit(line)
            return EXIT_HOLD
        if not isinstance(resolution, ReadyResolution):
            resolution = ReadyResolution()

        try:
            if request.trials and not (existing and not request.trials):
                plan = build_explicit_plan(
                    request.trials, inventory, hardware_plan, resolution, limits
                )
            elif existing is not None:
                plan = plan_from_previous_evidence(
                    existing.evidence, inventory, hardware_plan, resolution
                )
            else:
                plan = build_default_plan(
                    inventory, hardware_plan, resolution, limits
                )
        except MeasurementCommandError as error:
            emit(f"Ultra-parallel capacity measurement: {error}")
            emit(
                "No Day Folder was checked. No benchmark ran and no profile was "
                "changed. List targets or supply valid --trial target keys."
            )
            return EXIT_MALFORMED
        except cp.CapacityHoldError as error:
            for line in _hold_lines(str(error)):
                emit(line)
            return EXIT_HOLD

        if not plan.rows:
            message = (
                "No ready physical adapter and production recipe was found for "
                "this measurement. No capacity was measured or granted."
            )
            if plan.coverage_notes:
                message += " Details: " + "; ".join(plan.coverage_notes[:5])
            for line in _hold_lines(message):
                emit(line)
            return EXIT_HOLD

        profile_line = f"Capacity profile: {profile}"
        try:
            environment = environment_reader(
                inventory, hardware_plan, plan.ready_targets, tool_path
            )
        except cp.CapacityHoldError as error:
            for line in _hold_lines(str(error)):
                emit(line)
            return EXIT_HOLD
        except Exception as error:
            for line in _hold_lines(
                f"Environment/tool readiness failed: {error}. No benchmark ran."
            ):
                emit(line)
            return EXIT_HOLD

        scratch_base = scratch_root or tempfile.gettempdir()
        try:
            available = int(free_space(scratch_base))
        except Exception as error:
            for line in _hold_lines(
                f"Scratch free space could not be checked: {error}. No benchmark ran."
            ):
                emit(line)
            return EXIT_HOLD
        required = limits.max_scratch_bytes + limits.headroom_bytes
        if available < required:
            for line in _hold_lines(
                f"Only {available} bytes are free on the scratch volume; the "
                f"benchmark requires {required} bytes (8 GiB disposable budget "
                "plus 4 GiB headroom). No benchmark ran and the previous profile "
                "was left intact."
            ):
                emit(line)
            return EXIT_HOLD

        started = now_utc()
        started_monotonic = time.monotonic()
        deadline = started_monotonic + limits.overall_seconds
        try:
            work_dir = tempfile.mkdtemp(prefix="tgui-capacity-", dir=scratch_base)
        except OSError as error:
            for line in _hold_lines(
                f"Could not create the owned disposable scratch folder: {error}. "
                "No benchmark ran."
            ):
                emit(line)
            return EXIT_HOLD

        backend = backend_factory(tool_path, limits)
        fixture = backend.prepare_fixture(
            work_dir, fixture_variants(), limits, deadline, stop_event
        )
        owned_paths = list(fixture.paths.values())
        if not fixture.ok:
            children_confirmed, confirm_reason = backend.shutdown_and_confirm()
            cleanup_outcome = backend.cleanup_owned(work_dir, owned_paths)
            message = f"Fixture preparation did not complete: {fixture.reason or 'unknown failure'}."
            if not children_confirmed:
                message += f" Owned child cleanup was not confirmed ({confirm_reason})."
            for line in _hold_lines(
                message
                + " The previous profile was left intact and no capacity was granted."
            ):
                emit(line)
            if cleanup_outcome.leftovers:
                emit(
                    "Scratch remainder reported (only owned paths were targeted): "
                    + ", ".join(cleanup_outcome.leftovers)
                )
            return EXIT_HOLD

        trials: List[dict] = []
        baseline_passed: set = set()
        mixed_stopped = False
        explicit_stopped = False
        publish_allowed = True
        hard_disk_fault = False
        budget_exhausted = False

        for row_index, row in enumerate(plan.rows):
            vector = row.vector_dict()
            reason = ""
            verdict = "not_tested"
            repeats: List[dict] = []
            if stop_event.is_set():
                verdict = "not_tested"
                reason = "benchmark was stopped before this row"
            elif budget_exhausted or time.monotonic() >= deadline:
                budget_exhausted = True
                verdict = "not_tested"
                reason = "overall benchmark time budget reached before this row"
            elif row.lane == "baseline":
                if row.vector[0][0] not in plan.ready_targets:
                    detail = plan.target_details.get(row.vector[0][0])
                    verdict = "failed"
                    reason = (
                        "serial one-encode readiness failed for this target: "
                        + (detail.reason if detail and detail.reason else "not ready")
                    )
                else:
                    for repeat_index in range(limits.repeats):
                        if stop_event.is_set():
                            verdict = "aborted"
                            reason = "benchmark stopped"
                            break
                        if time.monotonic() >= deadline:
                            verdict = "not_tested"
                            reason = "overall benchmark time budget reached"
                            budget_exhausted = True
                            break
                        repeat_verdict, repeat_reason, record = _execute_repeat(
                            row=row,
                            row_index=row_index,
                            repeat_index=repeat_index,
                            plan=plan,
                            fixture_paths=fixture.paths,
                            work_dir=work_dir,
                            backend=backend,
                            limits=limits,
                            deadline=deadline,
                            stop_event=stop_event,
                        )
                        if record is not None:
                            repeats.append(record)
                        if repeat_verdict != "passed":
                            verdict = repeat_verdict
                            reason = repeat_reason
                            break
                        verdict = "passed"
                        reason = repeat_reason
                    if verdict == "passed":
                        baseline_passed.add(row.vector[0][0])
            elif row.lane == "pair":
                missing = [key for key in vector if key not in baseline_passed]
                if missing:
                    verdict = "not_tested"
                    reason = "required baseline did not pass for " + ", ".join(missing)
                else:
                    for repeat_index in range(limits.repeats):
                        if stop_event.is_set():
                            verdict = "aborted"
                            reason = "benchmark stopped"
                            break
                        if time.monotonic() >= deadline:
                            verdict = "not_tested"
                            reason = "overall benchmark time budget reached"
                            budget_exhausted = True
                            break
                        repeat_verdict, repeat_reason, record = _execute_repeat(
                            row=row,
                            row_index=row_index,
                            repeat_index=repeat_index,
                            plan=plan,
                            fixture_paths=fixture.paths,
                            work_dir=work_dir,
                            backend=backend,
                            limits=limits,
                            deadline=deadline,
                            stop_event=stop_event,
                        )
                        if record is not None:
                            repeats.append(record)
                        if repeat_verdict != "passed":
                            verdict = repeat_verdict
                            reason = repeat_reason
                            break
                        verdict = "passed"
                        reason = repeat_reason
            elif row.lane == "mixed":
                if mixed_stopped:
                    verdict = "not_tested"
                    reason = "previous mixed step did not pass"
                else:
                    missing = [key for key in vector if key not in baseline_passed]
                    if missing:
                        verdict = "not_tested"
                        reason = "required baseline did not pass for " + ", ".join(missing)
                        mixed_stopped = True
                    else:
                        for repeat_index in range(limits.repeats):
                            if stop_event.is_set():
                                verdict = "aborted"
                                reason = "benchmark stopped"
                                break
                            if time.monotonic() >= deadline:
                                verdict = "not_tested"
                                reason = "overall benchmark time budget reached"
                                budget_exhausted = True
                                break
                            repeat_verdict, repeat_reason, record = _execute_repeat(
                                row=row,
                                row_index=row_index,
                                repeat_index=repeat_index,
                                plan=plan,
                                fixture_paths=fixture.paths,
                                work_dir=work_dir,
                                backend=backend,
                                limits=limits,
                                deadline=deadline,
                                stop_event=stop_event,
                            )
                            if record is not None:
                                repeats.append(record)
                            if repeat_verdict != "passed":
                                verdict = repeat_verdict
                                reason = repeat_reason
                                break
                            verdict = "passed"
                            reason = repeat_reason
                        if verdict != "passed":
                            mixed_stopped = True
            else:  # explicit joint path
                if explicit_stopped:
                    verdict = "not_tested"
                    reason = "previous joint step did not pass"
                else:
                    missing = [key for key in vector if key not in baseline_passed]
                    if missing:
                        verdict = "not_tested"
                        reason = "required baseline did not pass for " + ", ".join(missing)
                        explicit_stopped = True
                    else:
                        for repeat_index in range(limits.repeats):
                            if stop_event.is_set():
                                verdict = "aborted"
                                reason = "benchmark stopped"
                                break
                            if time.monotonic() >= deadline:
                                verdict = "not_tested"
                                reason = "overall benchmark time budget reached"
                                budget_exhausted = True
                                break
                            repeat_verdict, repeat_reason, record = _execute_repeat(
                                row=row,
                                row_index=row_index,
                                repeat_index=repeat_index,
                                plan=plan,
                                fixture_paths=fixture.paths,
                                work_dir=work_dir,
                                backend=backend,
                                limits=limits,
                                deadline=deadline,
                                stop_event=stop_event,
                            )
                            if record is not None:
                                repeats.append(record)
                            if repeat_verdict != "passed":
                                verdict = repeat_verdict
                                reason = repeat_reason
                                break
                            verdict = "passed"
                            reason = repeat_reason
                        if verdict != "passed":
                            explicit_stopped = True

            trials.append(
                {
                    "vector": vector,
                    "phase": row.phase,
                    "verdict": verdict,
                    "reason": reason,
                    "repeats": repeats,
                }
            )
            if stop_event.is_set():
                publish_allowed = False
            # A hard disk failure or stop is classified from the failure text.
            lowered_reason = reason.lower()
            if "no space" in lowered_reason or "disk full" in lowered_reason:
                hard_disk_fault = True
                publish_allowed = False
                budget_exhausted = True

        children_confirmed, confirm_reason = backend.shutdown_and_confirm()
        if not children_confirmed:
            publish_allowed = False
        cleanup_outcome = backend.cleanup_owned(work_dir, owned_paths)

        completed = now_utc()
        evidence = {
            "schema_version": cp.EVIDENCE_SCHEMA_VERSION,
            "measurement_id": id_factory(),
            "started_utc": _utc_text(started),
            "completed_utc": _utc_text(completed),
            "protocol_version": cp.PROTOCOL_VERSION,
            "environment": environment,
            "fixture": fixture_descriptor(),
            "targets": {
                key: detail.evidence_dict()
                for key, detail in plan.target_details.items()
            },
            "trial_ceiling": {key: int(value) for key, value in plan.ceiling.items()},
            "plan_strategy": {
                "name": plan.name,
                "rows": [
                    {
                        "phase": row.phase,
                        "vector": row.vector_dict(),
                        "lane": row.lane,
                    }
                    for row in plan.rows
                ],
            },
            "trials": trials,
            "recommendation": {
                "vector": {},
                "normalized_score": None,
                "reason": "measurement has not yet been ranked",
            },
        }
        existing_requested = (
            existing.raw["requested"] if existing is not None else None
        )
        env, targets = _target_evidence_map(
            plan,
            environment,
            existing.evidence if existing is not None else None,
            existing_requested,
        )
        evidence["environment"] = env
        evidence["targets"] = targets
        evidence["recommendation"] = build_recommendation(evidence, plan)
        evidence = validate_internal_evidence(evidence)

        positive = bool(evidence["recommendation"]["vector"])
        if not positive or not publish_allowed or hard_disk_fault:
            lines = build_performance_report(
                evidence,
                {
                    "measurement_id": evidence["measurement_id"],
                    "evidence_digest": "0" * 64,
                    "requested": existing_requested
                    or {"total_slots": 0, "adapter_slots": {}, "target_slots": {}},
                },
                profile=profile,
                paths=paths,
                evidence_path=paths.directory,
                evidence_digest="",
                review_id=None,
                successful=False,
            )
            lines.append("Capacity profile: " + profile)
            if hard_disk_fault:
                lines.insert(
                    1,
                    "Stopped on a hard disk/output bound; no new active "
                    "measurement was published.",
                )
            if not children_confirmed:
                lines.insert(
                    1,
                    "Owned child cleanup could not be confirmed: "
                    + confirm_reason,
                )
            if cleanup_outcome and cleanup_outcome.leftovers:
                lines.append(
                    "Scratch remainder reported (only owned paths were targeted): "
                    + ", ".join(cleanup_outcome.leftovers)
                )
            for line in lines:
                emit(line)
            return EXIT_HOLD

        evidence_bytes = cp.canonical_json_bytes(evidence)
        evidence_digest = hashlib.sha256(evidence_bytes).hexdigest()
        evidence_path = paths.evidence_path(evidence["measurement_id"])
        if os.path.exists(evidence_path):
            for line in _hold_lines(
                "A managed evidence file with the new measurement ID already "
                "exists; refusing to overwrite it. No profile was replaced."
            ):
                emit(line)
            return EXIT_HOLD

        if existing is not None:
            requested = json.loads(json.dumps(existing.raw["requested"]))
        else:
            rec_vector = evidence["recommendation"]["vector"]
            adapter_slots: Dict[str, int] = {}
            for key, count in rec_vector.items():
                adapter = key.split("/", 1)[0]
                adapter_slots[adapter] = adapter_slots.get(adapter, 0) + int(count)
            requested = {
                "total_slots": sum(int(v) for v in rec_vector.values()),
                "adapter_slots": adapter_slots,
                "target_slots": {
                    key: int(count) for key, count in rec_vector.items()
                },
            }
        policy_raw = {
            "schema_version": cp.INTERNAL_POLICY_SCHEMA_VERSION,
            "measurement_id": evidence["measurement_id"],
            "evidence_digest": evidence_digest,
            "requested": requested,
        }
        try:
            policy_checked = cp.validate_policy(
                policy_raw, evidence, evidence_digest, what="proposed capacity policy"
            )
        except cp.CapacityFormatError as error:
            for line in _hold_lines(
                f"The proposed capacity policy was invalid ({error}); no profile "
                "was replaced."
            ):
                emit(line)
            return EXIT_HOLD

        try:
            cp.ensure_profile_directory(paths)
            cp.atomic_write_bytes(evidence_path, evidence_bytes)
        except (OSError, cp.CapacityProfileError) as error:
            for line in _hold_lines(
                f"The measurement evidence could not be written ({error}); no "
                "profile was replaced."
            ):
                emit(line)
            return EXIT_HOLD
        adapter_names = {
            cp.adapter_key(adapter.identity): adapter.description
            for adapter in hardware_plan.adapters
        }
        try:
            cp.atomic_write_bytes(
                paths.policy,
                cp.policy_file_bytes(
                    policy_checked,
                    evidence,
                    evidence_digest,
                    adapter_names=adapter_names,
                ),
            )
        except Exception as error:
            try:
                if os.path.exists(evidence_path):
                    os.unlink(evidence_path)
            except OSError:
                pass
            for line in _hold_lines(
                f"The proposed policy could not be written ({error}); the previous "
                "complete profile was left intact and no capacity was granted."
            ):
                emit(line)
            return EXIT_HOLD

        approval_note = ""
        if os.path.exists(paths.approval):
            try:
                os.unlink(paths.approval)
            except OSError as error:
                approval_note = (
                    f"Note: the old approval file could not be removed ({error}), "
                    "but it no longer matches the new measurement and cannot approve it."
                )

        policy_digest = cp.canonical_policy_digest(policy_checked)
        candidate_review_id = cp.compute_review_id(
            profile, evidence_digest, policy_digest
        )
        grant_problems = cp.policy_grant_problems(policy_checked, evidence)
        review_id = candidate_review_id if not grant_problems else None

        lines = build_performance_report(
            evidence,
            policy_checked,
            profile=profile,
            paths=paths,
            evidence_path=evidence_path,
            evidence_digest=evidence_digest,
            review_id=review_id,
            successful=True,
        )
        if existing is not None and grant_problems:
            lines.append(
                "Refresh published new evidence and preserved the operator's "
                "requested counts. The old approval is invalid and the preserved "
                "request is not yet a valid grant; edit policy.json or review again."
            )
        if approval_note:
            lines.append(approval_note)
        if cleanup_outcome:
            lines.append(
                f"Scratch cleanup: removed {cleanup_outcome.removed} owned file(s)"
                + (
                    "; remaining: " + ", ".join(cleanup_outcome.leftovers)
                    if cleanup_outcome.leftovers
                    else ""
                )
                + (
                    "; errors: " + "; ".join(cleanup_outcome.errors)
                    if cleanup_outcome.errors
                    else ""
                )
            )
        if not grant_problems:
            lines.append(
                "Proposal pending review/approval: this measurement did not "
                "approve capacity or process any day."
            )
        for line in lines:
            emit(line)
        return EXIT_READY

    except KeyboardInterrupt:
        try:
            if backend is not None:
                children_confirmed, confirm_reason = backend.shutdown_and_confirm()
        except Exception:
            children_confirmed = False
        for line in _hold_lines(
            "The capacity measurement was interrupted; the previous complete "
            "profile was left intact and no capacity was granted."
        ):
            emit(line)
        return EXIT_HOLD
    except cp.CapacityProfileError as error:
        emit(f"Ultra-parallel capacity measurement: {error}")
        emit(
            "No Day Folder was checked. No profile was replaced and no cleanup started."
        )
        return EXIT_MALFORMED
    except cp.CapacityHoldError as error:
        for line in _hold_lines(str(error)):
            emit(line)
        return EXIT_HOLD
    except OSError as error:
        for line in _hold_lines(
            f"Capacity measurement stopped on an operational error: {error}. The "
            "previous complete profile was left intact."
        ):
            emit(line)
        return EXIT_HOLD
    except Exception as error:
        for line in _hold_lines(
            f"Capacity measurement could not complete ({error}). The previous "
            "complete profile was left intact and no capacity was granted."
        ):
            emit(line)
        return EXIT_HOLD
    finally:
        if backend is not None:
            try:
                children_confirmed, _confirm_reason = backend.shutdown_and_confirm()
            except Exception:
                children_confirmed = False
            if work_dir is not None and cleanup_outcome is None:
                try:
                    backend.cleanup_owned(work_dir, owned_paths)
                except Exception:
                    pass
        if profile_lock is not None:
            try:
                profile_lock.release()
            except Exception:
                pass
        if token is not None:
            if children_confirmed:
                try:
                    token.release()
                except Exception:
                    pass
            else:
                # Keep the machine-wide token held (until this process exits)
                # when owned children could not be confirmed gone.
                _HELD_TOKENS.append(token)


def validate_internal_evidence(evidence: dict) -> dict:
    """Validate one in-memory evidence document and return it."""
    try:
        cp.validate_evidence(evidence)
    except cp.CapacityFormatError as error:
        raise MeasurementHold(
            f"Generated capacity evidence failed its own schema validation: {error}"
        ) from None
    return evidence
