"""Ultra-parallel Daily Cleanup command routing and read-only inventory.

This module owns the early new-mode command line contract for the Windows
manual entry point.  The bare ``--ultra-parallel`` action lists identified
hardware targets only.  It does not probe FFmpeg, measure capacity, inspect a
Day Folder, acquire a lease, write a log or touch a capacity profile.

The measurement, review, approval and processing actions are routed through
separate handlers so later tickets can fill them in without re-parsing the
command line or changing the inventory path.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import capacity_measurement
from . import capacity_review
from . import clip_normalizer
from . import hardware_encoding

ULTRA_SWITCH = "--ultra-parallel"
MEASURE_SWITCH = "--measure-capacity"
REVIEW_SWITCH = "--review-capacity"
APPROVE_SWITCH = "--approve-capacity"
PROCESS_SWITCH = "--process"
PROFILE_SWITCH = "--capacity-profile"
TRIAL_SWITCH = "--trial"

NEW_MODE_FLAGS = (
    ULTRA_SWITCH,
    MEASURE_SWITCH,
    REVIEW_SWITCH,
    APPROVE_SWITCH,
    PROCESS_SWITCH,
    PROFILE_SWITCH,
    TRIAL_SWITCH,
)

LEGACY_INCOMPATIBLE_FLAGS = (
    "--hardware-only",
    "--check",
    "--check-cleanup",
    "--encoder",
    "--merge-leftovers",
)

ACTION_BY_FLAG = {
    MEASURE_SWITCH: "measure",
    REVIEW_SWITCH: "review",
    APPROVE_SWITCH: "approve",
    PROCESS_SWITCH: "process",
}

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
TARGET_KEY_PATTERN = re.compile(
    r"pci-[0-9a-f]{64}/(" + "|".join(ALLOWED_ENCODERS) + r")/("
    + "|".join(BOX_NAMES)
    + r")"
)
TRIAL_COUNT_PATTERN = re.compile(r"(?:[1-9]|1[0-6])")

EXIT_READY = 0
EXIT_HOLD = 1
EXIT_MALFORMED = 2


class UltraCommandError(ValueError):
    """A malformed or incompatible ultra-parallel command line."""


@dataclass(frozen=True)
class UltraRequest:
    """One validated new-mode command line request."""

    action: str
    profile: Optional[str] = None
    trials: Tuple[Tuple[str, int], ...] = ()
    approval_id: Optional[str] = None
    day_folder: Optional[str] = None
    help_requested: bool = False


def _flag_name(token: str) -> str:
    return token.split("=", 1)[0]


def command_requested(argv: Sequence[str]) -> bool:
    """Return True when the arguments belong to the ultra-parallel command."""
    return any(_flag_name(token) in NEW_MODE_FLAGS for token in argv)


def help_text() -> str:
    """Return the new-mode help with examples, without probing anything."""
    return "\n".join(
        (
            "usage: daily_cleanup.py --ultra-parallel [ACTION] [OPTIONS]",
            "",
            "Manual Windows ultra-parallel Daily Cleanup (opt-in, one run only).",
            "Bare inventory identifies physical hardware targets and skip reasons.",
            "It does not measure capacity, inspect a Day Folder, write a profile",
            "or write a log file.",
            "",
            "Actions (mutually exclusive; a Day Folder is accepted only with --process):",
            "  --ultra-parallel",
            "      Identify hardware targets only. Identification only — no cleanup started.",
            "  --measure-capacity [--capacity-profile NAME] [--trial TARGET=COUNT ...]",
            "      Measure disposable sample encodes and write a proposed policy.",
            "  --review-capacity [--capacity-profile NAME]",
            "      Read-only review of measured, recommended and requested limits.",
            "  --approve-capacity REVIEW_ID [--capacity-profile NAME]",
            "      Approve one exact reviewed capacity request without touching a day.",
            "  --process [--capacity-profile NAME] DAY_FOLDER",
            "      Process one chosen Day Folder using reviewed limits only.",
            "",
            "Examples:",
            "  python daily_cleanup.py --ultra-parallel",
            "  python daily_cleanup.py --ultra-parallel --measure-capacity",
            "  python daily_cleanup.py --ultra-parallel --review-capacity",
            "  python daily_cleanup.py --ultra-parallel --approve-capacity REVIEW_ID",
            "  python daily_cleanup.py --ultra-parallel --process DAY_FOLDER",
            "",
            "--hardware-only, --check, --check-cleanup, --encoder and",
            "--merge-leftovers cannot be combined with --ultra-parallel.",
            "Help and argument errors never probe hardware or touch a Day Folder.",
        )
    )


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


def _parse_trial(text: str) -> Tuple[str, int]:
    if "=" not in text:
        raise UltraCommandError(
            f"Malformed --trial '{text}'; use TARGET=COUNT, for example "
            "pci-<64 hex>/hevc_nvenc/wide=2."
        )
    target, count_text = text.rsplit("=", 1)
    if not TARGET_KEY_PATTERN.fullmatch(target):
        raise UltraCommandError(
            f"Malformed --trial target '{target}'; the target key must be "
            "pci-<64 lowercase hex>/<hardware encoder>/<wide|portrait|square>."
        )
    if not TRIAL_COUNT_PATTERN.fullmatch(count_text):
        raise UltraCommandError(
            f"Malformed --trial count '{count_text}'; use a whole number from 1 to 16."
        )
    return target, int(count_text)


def _option_value(
    argv: Sequence[str],
    index: int,
    inline_value: Optional[str],
    name: str,
) -> Tuple[str, int]:
    if inline_value is not None:
        return inline_value, index + 1
    if index + 1 >= len(argv):
        raise UltraCommandError(f"{name} requires a value.")
    return argv[index + 1], index + 2


def parse_ultra_command(argv: Sequence[str]) -> UltraRequest:
    """Parse and validate one early-routed new-mode command line."""
    arguments = list(argv)
    if any(token in ("-h", "--help") for token in arguments):
        return UltraRequest(action="help", help_requested=True)

    counts: Dict[str, int] = {name: 0 for name in NEW_MODE_FLAGS}
    actions: List[str] = []
    approval_ids: List[str] = []
    profiles: List[str] = []
    trial_texts: List[str] = []
    positionals: List[str] = []
    incompatible: List[str] = []

    index = 0
    while index < len(arguments):
        token = arguments[index]
        inline_value: Optional[str] = None
        name = token
        if token.startswith("--") and "=" in token:
            name, inline_value = token.split("=", 1)
        if name in NEW_MODE_FLAGS:
            counts[name] += 1
            if name == ULTRA_SWITCH:
                if inline_value is not None:
                    raise UltraCommandError(
                        f"{ULTRA_SWITCH} does not take a value."
                    )
                index += 1
            elif name in (MEASURE_SWITCH, REVIEW_SWITCH, PROCESS_SWITCH):
                if inline_value is not None:
                    raise UltraCommandError(f"{name} does not take a value.")
                actions.append(ACTION_BY_FLAG[name])
                index += 1
            elif name == APPROVE_SWITCH:
                value, index = _option_value(
                    arguments, index, inline_value, name
                )
                approval_ids.append(value)
                actions.append("approve")
            elif name == PROFILE_SWITCH:
                value, index = _option_value(
                    arguments, index, inline_value, name
                )
                profiles.append(value)
            elif name == TRIAL_SWITCH:
                value, index = _option_value(
                    arguments, index, inline_value, name
                )
                trial_texts.append(value)
            continue
        if name in LEGACY_INCOMPATIBLE_FLAGS:
            incompatible.append(name)
            index += 1
            continue
        if token.startswith("-"):
            raise UltraCommandError(f"Unknown ultra-parallel option '{token}'.")
        positionals.append(token)
        index += 1

    if counts[ULTRA_SWITCH] == 0:
        raise UltraCommandError(
            "New-mode options require --ultra-parallel; no Day Folder was checked."
        )
    if counts[ULTRA_SWITCH] > 1:
        raise UltraCommandError("--ultra-parallel was repeated.")
    if incompatible:
        raise UltraCommandError(
            f"{incompatible[0]} cannot be combined with --ultra-parallel."
        )
    for name in NEW_MODE_FLAGS:
        if name == TRIAL_SWITCH:
            continue
        if counts[name] > 1:
            raise UltraCommandError(f"{name} was repeated.")
    if len(actions) > 1:
        raise UltraCommandError(
            "Ultra-parallel actions are mutually exclusive: choose only one "
            "of --measure-capacity, --review-capacity, --approve-capacity and "
            "--process."
        )
    action = actions[0] if actions else "inventory"

    profile: Optional[str] = None
    if profiles:
        profile = profiles[0]
        if not PROFILE_NAME_PATTERN.fullmatch(profile):
            raise UltraCommandError(
                f"Malformed capacity profile name '{profile}'; use lowercase "
                "letters, digits and hyphens, starting with a letter, at most "
                "32 characters."
            )
        if action == "inventory":
            raise UltraCommandError(
                "--capacity-profile is not accepted for bare inventory; give "
                "one of the explicit capacity actions."
            )

    approval_id: Optional[str] = None
    if action == "approve":
        approval_id = approval_ids[0]
        if not REVIEW_ID_PATTERN.fullmatch(approval_id):
            raise UltraCommandError(
                f"Malformed review ID '{approval_id}'; use the full lowercase "
                "64-character SHA-256 review ID printed by review or measurement."
            )

    trials: List[Tuple[str, int]] = []
    if trial_texts:
        if action != "measure":
            raise UltraCommandError(
                "--trial is accepted only with --measure-capacity."
            )
        seen = set()
        total = 0
        for text in trial_texts:
            target, count = _parse_trial(text)
            if target in seen:
                raise UltraCommandError(
                    f"The target '{target}' was requested more than once in --trial."
                )
            seen.add(target)
            total += count
            trials.append((target, count))
        if total > 16:
            raise UltraCommandError(
                "The --trial counts add up to more than 16 simultaneous encodes."
            )

    if action == "process":
        if len(positionals) != 1 or not positionals[0]:
            raise UltraCommandError(
                "--process requires exactly one Day Folder and no other "
                "positional arguments."
            )
        day_folder: Optional[str] = positionals[0]
    else:
        if positionals:
            raise UltraCommandError(
                f"A Day Folder is not accepted with the '{action}' action; a "
                "Day Folder is refused everywhere except --process."
            )
        day_folder = None

    return UltraRequest(
        action=action,
        profile=profile,
        trials=tuple(trials),
        approval_id=approval_id,
        day_folder=day_folder,
    )


# ---------------------------------------------------------------------------
# Read-only hardware inventory
# ---------------------------------------------------------------------------

def build_inventory_report(
    inventory: hardware_encoding.RawInventory,
) -> Tuple[Tuple[str, ...], int]:
    """Return inventory lines and an exit code for one raw discovery result."""
    lines: List[str] = [
        "Ultra-parallel hardware inventory",
        "Identification only — no cleanup started.",
    ]
    if inventory.problems:
        lines.append("Hardware discovery unavailable or incomplete:")
        for problem in inventory.problems:
            lines.append(f"  {problem}")
        lines.append(
            "Inventory failed: hardware could not be identified reliably. "
            "No Day Folder was checked, no profile was written, no benchmark "
            "ran, and no cleanup started."
        )
        return tuple(lines), EXIT_HOLD

    plan = hardware_encoding.plan_candidates(inventory)
    display_counts: Dict[str, int] = {}
    for adapter in plan.adapters:
        folded = adapter.description.casefold()
        display_counts[folded] = display_counts.get(folded, 0) + 1

    lines.append("")
    if plan.adapters:
        lines.append("Physical adapters identified:")
        for adapter in plan.adapters:
            key = adapter_key(adapter.identity)
            where = f", {adapter.location}" if adapter.location else ""
            detail = (
                f"  Adapter {key}: {adapter.description} "
                f"({adapter.backend}{where})"
            )
            if display_counts[adapter.description.casefold()] > 1:
                detail += (
                    " [display name shared by multiple physical adapters; "
                    "identified by physical key]"
                )
            lines.append(detail)
            lines.append(
                "    Physical PnP identity: "
                + canonical_pnp_identity(adapter.identity)
            )
    else:
        lines.append("Physical adapters identified: none")

    target_lines: List[str] = []
    seen_adapters: set = set()
    for candidate in plan.candidates:
        adapter = candidate.adapter
        if adapter.identity not in seen_adapters:
            seen_adapters.add(adapter.identity)
        key = adapter_key(adapter.identity)
        for box_name in BOX_NAMES:
            target = target_key(key, candidate.encoder.name, box_name)
            target_lines.append(
                f"  {target}  [{adapter.description} via {candidate.backend}, "
                f"{candidate.encoder.name}, {candidate.binding.selector}, "
                f"{box_name}]"
            )

    lines.append("")
    if target_lines:
        lines.append("Candidate hardware targets (identified, not measured):")
        lines.extend(target_lines)
    else:
        lines.append("Candidate hardware targets: none")

    lines.append("")
    lines.append("Skipped devices and bindings:")
    if plan.skips:
        for skip in plan.skips:
            lines.append(f"  {skip.line()}")
    else:
        lines.append("  none")

    lines.append("")
    if target_lines:
        lines.append(
            f"Identified {len(seen_adapters)} physical adapter(s) and "
            f"{len(target_lines)} candidate target key(s). "
            "Measured capacity: not measured."
        )
        lines.append(
            "No benchmark ran and no capacity was measured or approved. "
            "No Day Folder was checked. Identification only — no cleanup started."
        )
        return tuple(lines), EXIT_READY

    lines.append(
        "No eligible hardware target was identified. Hold: identification "
        "only — no cleanup started; Measured capacity: not measured."
    )
    lines.append(
        "No benchmark ran and no capacity was measured or approved. "
        "No Day Folder was checked. No software video encoder was substituted."
    )
    return tuple(lines), EXIT_READY


def run_inventory(
    *,
    emit: Callable[[str], None] = print,
    discover: Optional[Callable[[], hardware_encoding.RawInventory]] = None,
) -> int:
    """Identify hardware candidates only; never probe or touch a Day Folder."""
    discover = discover or hardware_encoding.discover_inventory
    try:
        inventory = discover()
    except Exception as error:
        inventory = hardware_encoding.RawInventory(
            problems=(f"device discovery failed: {error}",)
        )
    if not isinstance(inventory, hardware_encoding.RawInventory):
        inventory = hardware_encoding.RawInventory(
            problems=("device discovery returned an unavailable result",)
        )
    lines, code = build_inventory_report(inventory)
    for line in lines:
        emit(line)
    return code


# ---------------------------------------------------------------------------
# Actions owned by later tickets
# ---------------------------------------------------------------------------

def _later_action(request: UltraRequest, *, emit=print) -> int:
    action = request.action
    emit(
        f"Ultra-parallel '{action}' is not available in this build yet; no "
        "Day Folder was checked, no capacity was measured or approved, and no "
        "cleanup started."
    )
    return EXIT_HOLD


def run_measure_capacity(request: UltraRequest, *, emit=print, discover=None) -> int:
    return capacity_measurement.run_capacity_measurement(
        request, emit=emit, discover=discover
    )


def run_review_capacity(request: UltraRequest, *, emit=print, discover=None) -> int:
    return capacity_review.run_capacity_review(
        request, emit=emit, discover=discover
    )


def run_approve_capacity(request: UltraRequest, *, emit=print, discover=None) -> int:
    return capacity_review.run_capacity_approve(
        request, emit=emit, discover=discover
    )


def run_process(
    request: UltraRequest,
    *,
    emit=print,
    discover=None,
    environment=None,
) -> int:
    from . import ultra_process

    return ultra_process.run_process(
        request, emit=emit, discover=discover, environment=environment
    )


ACTION_HANDLERS = {
    "measure": run_measure_capacity,
    "review": run_review_capacity,
    "approve": run_approve_capacity,
    "process": run_process,
}


def run_action(
    request: UltraRequest,
    *,
    emit: Callable[[str], None] = print,
    discover: Optional[Callable[[], hardware_encoding.RawInventory]] = None,
) -> int:
    """Route one validated new-mode request to its action handler."""
    if request.action == "inventory":
        return run_inventory(emit=emit, discover=discover)
    handler = ACTION_HANDLERS.get(request.action)
    if handler is None:
        raise UltraCommandError(f"Unknown ultra-parallel action '{request.action}'.")
    return handler(request, emit=emit, discover=discover)
