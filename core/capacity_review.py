"""Read-only capacity review, exact approval receipt and approved snapshot.

This module owns the operator boundary between measurement and real cleanup:

* ``--review-capacity`` compares the saved evidence, recommendation, editable
  request, current machine identity and approval receipt.  It writes nothing.
* ``--approve-capacity REVIEW_ID`` repeats those checks and atomically writes
  one receipt for that exact review ID.  It never processes a Recording Day.
* ``build_approved_snapshot`` returns the immutable, checked snapshot handed to
  the processing command (ticket 08) after revalidating identity and freshly
  proving every enabled binding serially.  It never inspects a Day Folder.

Nothing here runs a benchmark, touches a Day Folder, writes cleanup logs or
substitutes another adapter/recipe.
"""

from __future__ import annotations

import copy
import datetime as _dt
import os
import types
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from . import capacity_measurement as cm
from . import capacity_profile as cp
from . import clip_normalizer
from . import hardware_encoding as hw

EXIT_READY = 0
EXIT_HOLD = 1
EXIT_MALFORMED = 2

STALE_AFTER = _dt.timedelta(days=30)
CLOCK_SKEW = _dt.timedelta(minutes=5)

_ENCODER_BACKEND = {
    "hevc_nvenc": hw.BACKEND_NVENC,
    "h264_nvenc": hw.BACKEND_NVENC,
    "hevc_amf": hw.BACKEND_AMF,
    "h264_amf": hw.BACKEND_AMF,
    "hevc_qsv": hw.BACKEND_QSV,
    "h264_qsv": hw.BACKEND_QSV,
}
_BOX_SHAPE = {
    "wide": clip_normalizer.LANDSCAPE,
    "portrait": clip_normalizer.PORTRAIT,
    "square": clip_normalizer.SQUARE,
}


def _utc_text(moment: _dt.datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=_dt.timezone.utc)
    return moment.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(text: str) -> _dt.datetime:
    return _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))


def _now(now_utc: Optional[Callable[[], _dt.datetime]]) -> _dt.datetime:
    moment = now_utc() if now_utc is not None else cm.default_now_utc()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=_dt.timezone.utc)
    return moment.astimezone(_dt.timezone.utc)


# ---------------------------------------------------------------------------
# Assessment of one saved profile against the current machine
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ReviewAssessment:
    profile: str
    paths: cp.ProfilePaths
    loaded: cp.LoadedPolicy
    policy: dict
    evidence: dict
    evidence_digest: str
    policy_digest: str
    candidate_review_id: str
    grant_problems: Tuple[str, ...]
    compatibility_problems: Tuple[str, ...]
    current_environment: Optional[dict]
    current_inventory: Optional[hw.RawInventory]
    current_plan: Optional[hw.HardwarePlan]
    current_targets: Mapping[str, hw.HardwareTarget]
    receipt: Optional[dict]
    receipt_problems: Tuple[str, ...]
    approval_valid: bool

    @property
    def review_id(self) -> Optional[str]:
        if self.grant_problems or self.compatibility_problems:
            return None
        return self.candidate_review_id

    @property
    def ready(self) -> bool:
        return self.approval_valid and self.review_id is not None


def _candidate_for_target(
    plan: hw.HardwarePlan,
    adapter: str,
    encoder: str,
    backend: str,
) -> Optional[hw.HardwareCandidate]:
    for candidate in plan.candidates:
        if (
            cp.adapter_key(candidate.adapter.identity) == adapter
            and candidate.encoder.name == encoder
            and candidate.backend == backend
        ):
            return candidate
    return None


def _check_identity_and_bindings(
    assessment_problems: List[str],
    *,
    profile: str,
    policy: dict,
    evidence: dict,
    now: _dt.datetime,
    discover: Callable[[], hw.RawInventory],
    environment_reader: Callable[..., dict],
    tool_path: str,
) -> Tuple[
    Optional[dict],
    Optional[hw.RawInventory],
    Optional[hw.HardwarePlan],
    Dict[str, hw.HardwareTarget],
]:
    problems = assessment_problems
    evidence_env = evidence["environment"]
    completed = _parse_utc(evidence["completed_utc"])
    if now - completed > STALE_AFTER:
        problems.append(
            f"measured evidence completed {evidence['completed_utc']} is older "
            "than 30 days; refresh it with --measure-capacity before approval"
        )
    if completed - now > CLOCK_SKEW:
        problems.append(
            f"the current clock is more than 5 minutes earlier than evidence "
            f"completion {evidence['completed_utc']}; fix the clock or measure again"
        )
    if int(evidence.get("protocol_version", 0)) != cp.PROTOCOL_VERSION:
        problems.append(
            "the capacity measurement protocol version changed; measure again"
        )
    if evidence_env.get("binding_revision") != hw.BINDING_REVISION:
        problems.append(
            "the hardware binding rules changed since this measurement; measure again"
        )
    if evidence_env.get("production_recipe_revision") != hw.PRODUCTION_RECIPE_REVISION:
        problems.append(
            "the production recipe rules changed since this measurement; measure again"
        )

    inventory: Optional[hw.RawInventory] = None
    plan: Optional[hw.HardwarePlan] = None
    current_env: Optional[dict] = None
    current_targets: Dict[str, hw.HardwareTarget] = {}
    requested = {
        key: int(count)
        for key, count in policy["requested"].get("target_slots", {}).items()
        if int(count) > 0
    }

    try:
        discovered = discover()
    except Exception as error:
        problems.append(
            f"current hardware could not be rediscovered ({error}); physical "
            "binding cannot be proved"
        )
        discovered = None
    if discovered is not None:
        if not isinstance(discovered, hw.RawInventory):
            problems.append("hardware discovery returned no usable inventory")
        elif discovered.problems:
            problems.append(
                "hardware discovery was incomplete: "
                + "; ".join(discovered.problems)
            )
        else:
            inventory = discovered
            plan = hw.plan_candidates(inventory)
            try:
                current_env = environment_reader(inventory, plan, {}, tool_path)
            except Exception as error:
                problems.append(
                    f"current tool/environment identity could not be read ({error})"
                )
                current_env = None

    if current_env is not None:
        if current_env.get("host_id") != evidence_env.get("host_id"):
            problems.append(
                "the host identity changed since this measurement; measure again "
                "on this machine"
            )
        if current_env.get("windows_build") != evidence_env.get("windows_build"):
            problems.append(
                "the Windows build changed since this measurement; measure again"
            )
        ev_tool = evidence_env.get("tool", {})
        cur_tool = current_env.get("tool", {})
        if (
            cur_tool.get("version") != ev_tool.get("version")
            or cur_tool.get("digest") != ev_tool.get("digest")
        ):
            problems.append(
                "the recording tool bytes or version changed since this "
                "measurement; measure again"
            )
        cur_adapters = current_env.get("adapters", {})
        for key, ev_adapter in sorted(evidence_env.get("adapters", {}).items()):
            cur_adapter = cur_adapters.get(key)
            if cur_adapter is None:
                problems.append(
                    f"physical adapter {key} is no longer identified "
                    "(lost physical binding)"
                )
                continue
            for field in ("pnp_id", "vendor_id", "device_id", "driver_id", "driver_version"):
                if cur_adapter.get(field) != ev_adapter.get(field):
                    problems.append(
                        f"adapter {key} {field} changed since this measurement; "
                        "measure again"
                    )

    if plan is not None:
        for key in sorted(requested):
            adapter, encoder, box = cp.split_target_key(key)
            entry = evidence["targets"].get(key)
            if entry is None:
                problems.append(
                    f"requested target {key} has no measured evidence entry "
                    "(inconsistent target key)"
                )
                continue
            if entry.get("readiness") != "ready":
                problems.append(
                    f"requested target {key} was not proved ready in the evidence "
                    f"({entry.get('reason') or 'not ready'})"
                )
                continue
            candidate = _candidate_for_target(
                plan, adapter, encoder, str(entry.get("backend"))
            )
            if candidate is None:
                problems.append(
                    f"lost physical binding for requested target {key}: the "
                    "physical adapter/backend/encoder no longer resolves positively"
                )
                continue
            shape = _BOX_SHAPE.get(box)
            if shape is None:
                problems.append(f"requested target {key} has an unknown Day Box")
                continue
            current_target = hw.HardwareTarget(
                candidate.adapter,
                candidate.encoder,
                candidate.backend,
                candidate.binding,
                hw.recipe_for(candidate.encoder, shape),
            )
            digest = hw.production_recipe_digest(current_target)
            if digest != entry.get("recipe_digest"):
                problems.append(
                    f"the production recipe identity for {key} changed since "
                    "this measurement; measure again"
                )
                continue
            current_targets[key] = current_target
    return current_env, inventory, plan, current_targets


def assess_loaded_profile(
    paths: cp.ProfilePaths,
    loaded: cp.LoadedPolicy,
    *,
    discover: Callable[[], hw.RawInventory],
    environment_reader: Callable[..., dict],
    now_utc: Optional[Callable[[], _dt.datetime]] = None,
    tool_path: str = clip_normalizer.DEFAULT_VIDEO_TOOL,
) -> ReviewAssessment:
    """Compare one validated policy/evidence pair with the current machine."""
    profile = paths.name
    evidence = loaded.evidence
    policy = loaded.normalized
    evidence_digest = loaded.evidence_digest
    policy_digest = loaded.digest
    candidate_review_id = cp.compute_review_id(
        profile, evidence_digest, policy_digest
    )
    now = _now(now_utc)

    grant_problems: List[str] = list(cp.policy_grant_problems(policy, evidence))
    requested = {
        key: int(count)
        for key, count in policy["requested"].get("target_slots", {}).items()
        if int(count) > 0
    }
    for key in sorted(requested):
        entry = evidence["targets"].get(key, {})
        if entry.get("readiness") != "ready":
            message = (
                f"requested target {key} was not proved ready by the serial "
                "one-job readiness check"
            )
            if message not in grant_problems:
                grant_problems.append(message)

    compatibility_problems: List[str] = []
    current_env, inventory, plan, current_targets = _check_identity_and_bindings(
        compatibility_problems,
        profile=profile,
        policy=policy,
        evidence=evidence,
        now=now,
        discover=discover,
        environment_reader=environment_reader,
        tool_path=tool_path,
    )

    receipt: Optional[dict] = None
    receipt_problems: List[str] = []
    if os.path.exists(paths.approval):
        receipt_data, _raw, _digest = cp.read_managed_json(
            paths.approval,
            max_bytes=cp.MAX_RECEIPT_BYTES,
            what="capacity approval receipt",
            allow_float=False,
        )
        receipt = cp.validate_receipt_shape(
            receipt_data, what="capacity approval receipt"
        )
        receipt_problems.extend(
            cp.receipt_mismatch_problems(
                receipt,
                profile=profile,
                evidence=evidence,
                evidence_digest=evidence_digest,
                policy=policy,
                what="capacity approval receipt",
            )
        )
        approved = _parse_utc(receipt["approved_utc"])
        if approved - now > CLOCK_SKEW:
            receipt_problems.append(
                "approval time is more than 5 minutes later than the current "
                "clock; fix the clock or approve again"
            )

    approval_valid = bool(
        receipt is not None
        and not receipt_problems
        and not grant_problems
        and not compatibility_problems
    )
    return ReviewAssessment(
        profile=profile,
        paths=paths,
        loaded=loaded,
        policy=policy,
        evidence=evidence,
        evidence_digest=evidence_digest,
        policy_digest=policy_digest,
        candidate_review_id=candidate_review_id,
        grant_problems=tuple(grant_problems),
        compatibility_problems=tuple(compatibility_problems),
        current_environment=current_env,
        current_inventory=inventory,
        current_plan=plan,
        current_targets=types.MappingProxyType(current_targets),
        receipt=receipt,
        receipt_problems=tuple(receipt_problems),
        approval_valid=approval_valid,
    )


# ---------------------------------------------------------------------------
# Review report
# ---------------------------------------------------------------------------

def _current_coverage_lines(
    evidence: dict,
    current_environment: Optional[dict],
) -> List[str]:
    lines: List[str] = []
    environment = current_environment
    if environment is None:
        environment = evidence.get("environment", {})
    adapters = environment.get("adapters", {})
    evidence_adapters = evidence.get("environment", {}).get("adapters", {})
    ready_keys = {
        key
        for key, entry in evidence.get("targets", {}).items()
        if entry.get("readiness") == "ready"
    }
    for adapter_key in sorted(adapters):
        if adapter_key not in evidence_adapters:
            lines.append(
                f"  adapter {adapter_key}: present now but absent from the "
                "measured evidence (uncovered, not measured)"
            )
        for box in cp.BOX_NAMES:
            if not any(
                key.startswith(adapter_key + "/") and key.endswith("/" + box)
                for key in ready_keys
            ):
                lines.append(
                    f"  {adapter_key}/{box}: no ready ordinary recipe measured "
                    "(uncovered)"
                )
    if not lines:
        lines.append(
            "  none in the measured/current adapter and Day Box set; only the "
            "exact measured recipes above are covered"
        )
    return lines


def render_review_lines(
    assessment: ReviewAssessment,
    *,
    approval_override: Optional[Tuple[str, ...]] = None,
) -> List[str]:
    """Return the read-only review report for one assessment."""
    lines = cm.build_performance_report(
        assessment.evidence,
        assessment.policy,
        profile=assessment.profile,
        paths=assessment.paths,
        evidence_path=assessment.loaded.evidence_path,
        evidence_digest=assessment.evidence_digest,
        review_id=assessment.review_id,
        successful=True,
        heading="Ultra-parallel capacity review",
        include_measurement_footer=False,
    )
    lines.insert(
        1,
        "Read-only review: no benchmark, no approval, no Day Folder check and "
        "no cleanup started.",
    )
    lines.append("")
    lines.append("Compatibility with this machine right now:")
    if assessment.compatibility_problems:
        for problem in assessment.compatibility_problems:
            lines.append(f"  - {problem}")
    else:
        lines.append(
            "  current hardware, driver, tool and recipe identities agree; "
            "every enabled target resolves to a positive physical binding."
        )
    lines.append("")
    lines.append("Uncovered adapter/Box recipes (current machine):")
    lines.extend(
        _current_coverage_lines(assessment.evidence, assessment.current_environment)
    )
    lines.append("")
    lines.append("Requested limits validation:")
    if assessment.grant_problems:
        for problem in assessment.grant_problems:
            lines.append(f"  - {problem}")
    else:
        lines.append(
            "  positive request covered by one passing joint vector; target, "
            "adapter, total and shared-domain limits are respected."
        )
    lines.append("")
    lines.append("Approval receipt:")
    lines.append(f"  Approval file: {assessment.paths.approval}")
    if approval_override is not None:
        for line in approval_override:
            lines.append(f"  {line}")
    elif assessment.receipt is None:
        lines.append("  Status: absent (pending explicit approval of this exact review ID)")
    elif assessment.receipt_problems:
        lines.append("  Status: not valid for the current request:")
        for problem in assessment.receipt_problems:
            lines.append(f"    - {problem}")
    else:
        lines.append(
            f"  Status: approved at {assessment.receipt['approved_utc']} for this "
            "exact review ID"
        )
    if assessment.review_id and not assessment.approval_valid and approval_override is None:
        lines.append(
            "  Next step: approve this exact review ID with --approve-capacity, "
            "then request --process for one Day Folder."
        )
    if not assessment.review_id:
        lines.append(
            "  No review ID is issued until the request and current machine "
            "identity pass validation."
        )
    lines.append("")
    if not assessment.grant_problems and not assessment.compatibility_problems:
        if approval_override is not None or assessment.approval_valid:
            lines.append(
                "Ready: the approval receipt matches this exact request. This "
                "review changes nothing; no Day Folder was checked and no "
                "cleanup started."
            )
        else:
            lines.append(
                "Review complete; approval pending. No Day Folder was checked. "
                "No cleanup started."
            )
    else:
        lines.append(
            "Hold: this review is not approvable yet. No Day Folder was checked. "
            "No cleanup started."
        )
    return lines


def _emit_hold(emit: Callable[[str], None], message: str) -> None:
    emit(message)
    emit(
        "No Day Folder was checked. No profile was changed and no cleanup started."
    )


def _default_profile_paths(profile: Optional[str]) -> cp.ProfilePaths:
    return cp.profile_paths(profile or "default")


def _load_without_writing(
    paths: cp.ProfilePaths, emit: Callable[[str], None], action: str
) -> Tuple[Optional[cp.LoadedPolicy], Optional[int]]:
    try:
        loaded = cp.load_validated_policy(paths)
    except cp.CapacityMissingError as error:
        emit(f"Ultra-parallel capacity {action}: capacity evidence is missing")
        _emit_hold(emit, f"{error}. Run --ultra-parallel --measure-capacity.")
        return None, EXIT_HOLD
    except cp.CapacityFormatError as error:
        emit(f"Ultra-parallel capacity {action}: malformed managed profile")
        emit(
            f"{error}. No measurement, approval or cleanup ran. No Day Folder "
            "was checked, and no profile was changed."
        )
        return None, EXIT_MALFORMED
    if loaded is None:
        emit(f"Ultra-parallel capacity {action}: no capacity profile yet")
        _emit_hold(
            emit,
            f"No policy file exists at '{paths.policy}'. Run "
            "--ultra-parallel --measure-capacity first.",
        )
        return None, EXIT_HOLD
    return loaded, None


# ---------------------------------------------------------------------------
# Command actions
# ---------------------------------------------------------------------------

def run_capacity_review(
    request: Any,
    *,
    emit: Callable[[str], None] = print,
    discover: Optional[Callable[[], hw.RawInventory]] = None,
    environment_reader: Optional[Callable[..., dict]] = None,
    now_utc: Optional[Callable[[], _dt.datetime]] = None,
    tool_path: Optional[str] = None,
) -> int:
    profile = request.profile or "default"
    try:
        paths = _default_profile_paths(profile)
    except cp.CapacityProfileError as error:
        emit(f"Ultra-parallel capacity review: {error}")
        return EXIT_MALFORMED
    loaded, error_code = _load_without_writing(paths, emit, "review")
    if error_code is not None:
        return error_code
    discover = discover or hw.discover_inventory
    environment_reader = environment_reader or cm.collect_environment
    tool_path = tool_path or clip_normalizer.DEFAULT_VIDEO_TOOL
    try:
        assessment = assess_loaded_profile(
            paths,
            loaded,
            discover=discover,
            environment_reader=environment_reader,
            now_utc=now_utc,
            tool_path=tool_path,
        )
    except cp.CapacityFormatError as error:
        emit("Ultra-parallel capacity review: malformed managed profile")
        emit(
            f"{error}. No Day Folder was checked, no profile was changed and no "
            "cleanup started."
        )
        return EXIT_MALFORMED
    for line in render_review_lines(assessment):
        emit(line)
    return EXIT_READY if assessment.ready else EXIT_HOLD


def run_capacity_approve(
    request: Any,
    *,
    emit: Callable[[str], None] = print,
    discover: Optional[Callable[[], hw.RawInventory]] = None,
    environment_reader: Optional[Callable[..., dict]] = None,
    now_utc: Optional[Callable[[], _dt.datetime]] = None,
    tool_path: Optional[str] = None,
    lock_factory: Optional[Callable[[cp.ProfilePaths], Any]] = None,
) -> int:
    profile = request.profile or "default"
    try:
        paths = _default_profile_paths(profile)
    except cp.CapacityProfileError as error:
        emit(f"Ultra-parallel capacity approval: {error}")
        return EXIT_MALFORMED
    discover = discover or hw.discover_inventory
    environment_reader = environment_reader or cm.collect_environment
    tool_path = tool_path or clip_normalizer.DEFAULT_VIDEO_TOOL
    lock_factory = lock_factory or cp.ProfileLock

    if not os.path.exists(paths.policy):
        loaded, error_code = _load_without_writing(paths, emit, "approval")
        return error_code or EXIT_HOLD

    lock = None
    try:
        try:
            lock = lock_factory(paths)
            lock.acquire()
        except cp.CapacityHoldError as error:
            emit("Ultra-parallel capacity approval: profile is busy")
            _emit_hold(
                emit,
                f"{error}. Nothing was approved and the approval file was not "
                "changed.",
            )
            return EXIT_HOLD

        loaded, error_code = _load_without_writing(paths, emit, "approval")
        if error_code is not None:
            return error_code
        try:
            assessment = assess_loaded_profile(
                paths,
                loaded,
                discover=discover,
                environment_reader=environment_reader,
                now_utc=now_utc,
                tool_path=tool_path,
            )
        except cp.CapacityFormatError as error:
            emit("Ultra-parallel capacity approval: malformed managed profile")
            emit(
                f"{error}. Nothing was approved, no Day Folder was checked and "
                "no cleanup started."
            )
            return EXIT_MALFORMED

        if assessment.review_id is None:
            lines = render_review_lines(assessment)
            lines.append(
                "Approval refused: the current request and machine identity do "
                "not form a valid positive proposal. No approval was recorded."
            )
            for line in lines:
                emit(line)
            return EXIT_HOLD

        if request.approval_id != assessment.review_id:
            lines = render_review_lines(assessment)
            lines.append(
                "Approval refused: the supplied review ID does not match the "
                "current reviewed request. No approval was recorded."
            )
            for line in lines:
                emit(line)
            return EXIT_HOLD

        approved_now = _now(now_utc)
        receipt = {
            "schema_version": cp.RECEIPT_SCHEMA_VERSION,
            "profile": profile,
            "approved_utc": _utc_text(approved_now),
            "measurement_id": assessment.evidence["measurement_id"],
            "evidence_digest": assessment.evidence_digest,
            "policy_digest": assessment.policy_digest,
            "review_id": assessment.review_id,
        }
        try:
            cp.ensure_profile_directory(paths)
            cp.atomic_write_bytes(
                paths.approval, cp.canonical_json_bytes(receipt)
            )
        except (OSError, cp.CapacityProfileError) as error:
            emit(
                f"Ultra-parallel capacity approval could not write the receipt "
                f"({error}); no capacity was approved and no Day Folder was checked."
            )
            return EXIT_HOLD
        lines = render_review_lines(
            assessment,
            approval_override=(
                f"Status: approved at {receipt['approved_utc']} for this exact review ID",
                "Approval recorded atomically; no prompt and no processing started.",
            ),
        )
        lines.append(
            "Next step: run --ultra-parallel --process DAY_FOLDER explicitly. "
            "No Day Folder was checked and no cleanup started."
        )
        for line in lines:
            emit(line)
        return EXIT_READY
    finally:
        if lock is not None:
            try:
                lock.release()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Checked, frozen snapshot handed to ticket 08 processing
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ProvedCapacityTarget:
    """One enabled target newly bound and proved on this machine."""

    target_key: str
    adapter_key: str
    encoder: str
    box: str
    backend: str
    selector: str
    recipe_digest: str
    rebound: bool
    target: hw.HardwareTarget


@dataclass(frozen=True)
class ApprovedSnapshot:
    """Immutable approved request plus freshly proved current bindings."""

    profile: str
    measurement_id: str
    review_id: str
    evidence_digest: str
    policy_digest: str
    approved_utc: str
    total_slots: int
    adapter_slots: Mapping[str, int]
    target_slots: Mapping[str, int]
    shared_domains: Tuple[dict, ...]
    targets: Mapping[str, ProvedCapacityTarget]


def build_approved_snapshot(
    profile: Optional[str] = None,
    *,
    discover: Optional[Callable[[], hw.RawInventory]] = None,
    environment_reader: Optional[Callable[..., dict]] = None,
    readiness_resolver: Optional[Callable[..., cm.ReadyResolution]] = None,
    now_utc: Optional[Callable[[], _dt.datetime]] = None,
    tool_path: Optional[str] = None,
) -> ApprovedSnapshot:
    """Return the checked approved snapshot after fresh serial binding proof.

    Raises CapacityFormatError for malformed managed data, CapacityMissingError
    for absent files, and CapacityHoldError for stale/invalid/unapproved
    profiles or lost/failed fresh binding proof.  Never touches a Day Folder.
    """
    paths = _default_profile_paths(profile)
    loaded = cp.load_validated_policy(paths)
    if loaded is None:
        raise cp.CapacityMissingError(
            f"No capacity policy exists at '{paths.policy}'; run "
            "--ultra-parallel --measure-capacity and approve it first. The "
            "identification gate did not pass and no Day Folder was checked."
        )
    discover = discover or hw.discover_inventory
    environment_reader = environment_reader or cm.collect_environment
    tool_path = tool_path or clip_normalizer.DEFAULT_VIDEO_TOOL
    assessment = assess_loaded_profile(
        paths,
        loaded,
        discover=discover,
        environment_reader=environment_reader,
        now_utc=now_utc,
        tool_path=tool_path,
    )
    if assessment.grant_problems or assessment.compatibility_problems:
        details = list(assessment.grant_problems) + list(
            assessment.compatibility_problems
        )
        raise cp.CapacityHoldError(
            "Approved capacity cannot be used: "
            + "; ".join(details)
            + ". The identification gate did not pass and no Day Folder was checked."
        )
    if assessment.receipt is None or assessment.receipt_problems:
        reason = (
            "no approval receipt exists for the current request"
            if assessment.receipt is None
            else "; ".join(assessment.receipt_problems)
        )
        raise cp.CapacityHoldError(
            f"Capacity approval is not valid: {reason}. Run --review-capacity "
            "and --approve-capacity first; no Day Folder was checked."
        )
    if not assessment.approval_valid or assessment.review_id is None:
        raise cp.CapacityHoldError(
            "Capacity approval is not valid for this exact request; no Day "
            "Folder was checked."
        )

    inventory = assessment.current_inventory
    plan = assessment.current_plan
    if inventory is None or plan is None:
        raise cp.CapacityHoldError(
            "Current physical inventory is unavailable; fresh binding proof "
            "cannot run and no Day Folder was checked."
        )
    resolver = readiness_resolver or cm.resolve_ready_targets
    try:
        resolution = resolver(inventory, plan, tool_path, cm.BenchmarkLimits())
    except cp.CapacityHoldError as error:
        raise cp.CapacityHoldError(
            f"Fresh enabled-binding proof could not run: {error}. No Day Folder "
            "was checked."
        ) from None
    except Exception as error:
        raise cp.CapacityHoldError(
            f"Fresh enabled-binding proof failed ({error}); no Day Folder was "
            "checked."
        ) from None
    if not isinstance(resolution, cm.ReadyResolution):
        resolution = cm.ReadyResolution()

    requested_targets = {
        key: int(count)
        for key, count in assessment.policy["requested"].get(
            "target_slots", {}
        ).items()
        if int(count) > 0
    }
    proved: Dict[str, ProvedCapacityTarget] = {}
    for key in sorted(requested_targets):
        adapter, encoder, box = cp.split_target_key(key)
        entry = assessment.evidence["targets"][key]
        fresh = resolution.targets.get(key)
        if fresh is None:
            reason = resolution.reasons.get(
                key, "serial fresh binding/readiness proof did not pass"
            )
            raise cp.CapacityHoldError(
                f"Fresh binding proof failed for enabled target {key}: {reason}. "
                "No substitute adapter or recipe was used and no Day Folder was "
                "checked."
            )
        if (
            cp.adapter_key(fresh.adapter.identity) != adapter
            or fresh.encoder.name != encoder
            or fresh.backend != entry.get("backend")
            or not hw.target_box_matches(fresh, _BOX_SHAPE[box])
            or not fresh.binding.selector
        ):
            raise cp.CapacityHoldError(
                f"Fresh binding proof for {key} did not positively rebind the "
                "same physical adapter/backend/encoder/Box recipe; no Day Folder "
                "was checked."
            )
        proven_digest = hw.production_recipe_digest(fresh)
        if proven_digest != entry.get("recipe_digest"):
            raise cp.CapacityHoldError(
                f"Fresh proved recipe identity for {key} differs from the "
                "approved evidence; measure and approve again. No Day Folder was "
                "checked."
            )
        proved[key] = ProvedCapacityTarget(
            target_key=key,
            adapter_key=adapter,
            encoder=encoder,
            box=box,
            backend=fresh.backend,
            selector=fresh.binding.selector,
            recipe_digest=proven_digest,
            rebound=fresh.binding.selector != entry.get("selector"),
            target=fresh,
        )

    adapter_slots = {
        adapter: int(count)
        for adapter, count in assessment.policy["requested"].get(
            "adapter_slots", {}
        ).items()
        if int(count) > 0
    }
    enabled = set(requested_targets)
    applicable_shared_domains = tuple(
        copy.deepcopy(domain)
        for domain in assessment.evidence["environment"].get("shared_domains", [])
        if any(key in enabled for key in domain.get("target_keys", []))
    )
    return ApprovedSnapshot(
        profile=paths.name,
        measurement_id=assessment.evidence["measurement_id"],
        review_id=assessment.review_id,
        evidence_digest=assessment.evidence_digest,
        policy_digest=assessment.policy_digest,
        approved_utc=assessment.receipt["approved_utc"],
        total_slots=int(assessment.policy["requested"]["total_slots"]),
        adapter_slots=types.MappingProxyType(dict(sorted(adapter_slots.items()))),
        target_slots=types.MappingProxyType(dict(sorted(requested_targets.items()))),
        shared_domains=applicable_shared_domains,
        targets=types.MappingProxyType(dict(sorted(proved.items()))),
    )
