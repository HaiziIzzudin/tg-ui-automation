"""Hardware-only video encoding policy and readiness probes for Windows.

This module owns the reusable part of the opt-in hardware mode:

* which physical Windows adapters are eligible and how a vendor backend's
  selector positively maps to one of them;
* what a *target* is (physical adapter, backend, explicit selector, codec and
  exact cleanup picture recipe);
* how a disposable recipe probe is built, bounded and independently verified;
* an invocation-local verdict cache.

The real run is wired by a later ticket.  This module deliberately does not
touch a Day Folder, the Processing Gate, a folder lease or the day note.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import clip_normalizer

logger = logging.getLogger(__name__)

# The hard cap for every discovery/probe/verification command and the fixed
# cooldown before one bounded re-probe of a busy target.
PROBE_TIMEOUT_SECONDS = 30.0
BUSY_COOLDOWN_SECONDS = 30.0

VENDOR_NVIDIA = 0x10DE
VENDOR_AMD = 0x1002
VENDOR_INTEL = 0x8086
VENDOR_MICROSOFT = 0x1414
SOFTWARE_ADAPTER_FLAG = 0x2

BACKEND_NVENC = "NVENC"
BACKEND_QSV = "QSV"
BACKEND_AMF = "AMF"

HARDWARE_KINDS = ("NVIDIA", "Intel", "AMD")
KIND_BACKEND = {
    "NVIDIA": BACKEND_NVENC,
    "Intel": BACKEND_QSV,
    "AMD": BACKEND_AMF,
}
VENDOR_BACKEND = {
    VENDOR_NVIDIA: BACKEND_NVENC,
    VENDOR_AMD: BACKEND_AMF,
    VENDOR_INTEL: BACKEND_QSV,
}

MAX_COMMAND_OUTPUT_BYTES = 256 * 1024


# ---------------------------------------------------------------------------
# Inventory, identity and policy
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DxgiAdapter:
    """One adapter entry exactly as the run-local DXGI enumeration lists it."""

    index: int
    luid_low: int
    luid_high: int
    description: str
    vendor_id: int
    device_id: int
    software: bool = False

    @property
    def luid(self) -> Tuple[int, int]:
        return (self.luid_low, self.luid_high)


@dataclass(frozen=True)
class PnpAdapter:
    """One Windows Display-class device and the LUID Windows assigned to it."""

    instance_id: str
    luid_low: int
    luid_high: int
    location: str = ""

    @property
    def luid(self) -> Tuple[int, int]:
        return (self.luid_low, self.luid_high)


@dataclass(frozen=True)
class CudaDevice:
    """One CUDA ordinal with its driver-reported name and adapter LUID."""

    ordinal: int
    name: str
    luid_low: int
    luid_high: int
    node_mask: int = 1

    @property
    def luid(self) -> Tuple[int, int]:
        return (self.luid_low, self.luid_high)


@dataclass(frozen=True)
class RawInventory:
    """Everything the environment reported before any policy was applied."""

    dxgi: Tuple[DxgiAdapter, ...] = ()
    pnp: Tuple[PnpAdapter, ...] = ()
    cuda: Tuple[CudaDevice, ...] = ()
    problems: Tuple[str, ...] = ()


@dataclass(frozen=True)
class PhysicalAdapter:
    """A real PCI display adapter, after aliases were folded together."""

    identity: str
    description: str
    vendor_id: int
    device_id: int
    luid_low: int
    luid_high: int
    dxgi_indices: Tuple[int, ...]
    backend: str
    location: str = ""

    @property
    def luid(self) -> Tuple[int, int]:
        return (self.luid_low, self.luid_high)

    @property
    def primary_dxgi_index(self) -> int:
        return self.dxgi_indices[0] if self.dxgi_indices else -1

    def label(self) -> str:
        where = f", {self.location}" if self.location else ""
        return f"{self.description} ({self.backend}{where})"


@dataclass(frozen=True)
class Skip:
    """A device or candidate that was excluded, and the plain reason why."""

    subject: str
    reason: str

    def line(self) -> str:
        return f"{self.subject}: {self.reason}"


@dataclass(frozen=True)
class Binding:
    """Explicit native selector arguments for one physical adapter/backend."""

    backend: str
    selector: str
    init_arguments: Tuple[str, ...]
    output_arguments: Tuple[str, ...]
    dxgi_index: int
    expected_vendor_id: int
    expected_device_id: int
    expected_description: str
    cuda_ordinal: Optional[int] = None
    cuda_name: str = ""


@dataclass(frozen=True)
class HardwareCandidate:
    """One eligible adapter/backend/encoder combination before its probe."""

    adapter: PhysicalAdapter
    encoder: clip_normalizer.Encoder
    backend: str
    binding: Binding

    @property
    def codec_family(self) -> str:
        return self.encoder.family


@dataclass(frozen=True)
class HardwarePlan:
    adapters: Tuple[PhysicalAdapter, ...]
    candidates: Tuple[HardwareCandidate, ...]
    skips: Tuple[Skip, ...]


def hardware_encoders() -> Tuple[clip_normalizer.Encoder, ...]:
    """Return the hardware rungs of the current Windows ladder in order."""
    return tuple(
        encoder
        for encoder in clip_normalizer.ENCODER_LADDER
        if encoder.kind in HARDWARE_KINDS
    )


def hardware_encoder_names() -> Tuple[str, ...]:
    return tuple(encoder.name for encoder in hardware_encoders())


def hardware_encoder_problem(name: Optional[str]) -> Optional[str]:
    """Return a plain error for a CPU or unknown pin under hardware-only, or None."""
    if name is None:
        return None
    encoder = clip_normalizer.encoder_by_name(name)
    if encoder is None:
        return (
            f"Unknown encoder '{name}'. Hardware-only choices: "
            + ", ".join(hardware_encoder_names())
            + "."
        )
    if encoder.kind not in HARDWARE_KINDS:
        return (
            f"Encoder '{name}' is a software encoder and cannot be used with "
            "--hardware-only. Hardware-only choices: "
            + ", ".join(hardware_encoder_names())
            + "."
        )
    return None


def _is_physical_pnp(instance_id: str) -> bool:
    return instance_id.upper().startswith("PCI\\")


def plan_candidates(inventory: RawInventory, pin: Optional[str] = None) -> HardwarePlan:
    """Correlate raw Windows inventory into physical adapters and candidates.

    Only adapters that are physically identified through their Windows PnP
    instance path and their run-local DXGI LUID become candidates.  DXGI
    aliases pointing at the same PnP device fold into one adapter; separate
    identical-model cards keep separate PCI instance paths.  Software, virtual
    and unmatched devices are reported as skips.
    """
    skips: List[Skip] = []
    virtual_entries: List[Tuple[str, DxgiAdapter, PnpAdapter]] = []
    pnp_groups: Dict[Tuple[int, int], List[PnpAdapter]] = {}
    for pnp in inventory.pnp:
        group = pnp_groups.setdefault(pnp.luid, [])
        if pnp not in group:
            group.append(pnp)
    pnp_by_luid: Dict[Tuple[int, int], PnpAdapter] = {}
    ambiguous_pnp_luids: Dict[Tuple[int, int], Tuple[str, ...]] = {}
    for luid, group in pnp_groups.items():
        identities = tuple(sorted({entry.instance_id.upper() for entry in group}))
        if len(identities) > 1:
            ambiguous_pnp_luids[luid] = identities
        else:
            pnp_by_luid[luid] = group[0]

    grouped: Dict[str, List[DxgiAdapter]] = {}
    group_order: List[str] = []
    group_pnp: Dict[str, PnpAdapter] = {}
    for dxgi in sorted(inventory.dxgi, key=lambda item: item.index):
        label = f"DXGI adapter {dxgi.index} ({dxgi.description})"
        if dxgi.software or dxgi.vendor_id == VENDOR_MICROSOFT:
            skips.append(Skip(label, "software renderer, not a physical GPU"))
            continue
        if dxgi.luid in ambiguous_pnp_luids:
            identities = ambiguous_pnp_luids[dxgi.luid]
            skips.append(
                Skip(
                    label,
                    "ambiguous binding: LUID "
                    f"{dxgi.luid[0]}:{dxgi.luid[1]} is shared by "
                    f"{len(identities)} physical devices ("
                    + ", ".join(identities)
                    + ")",
                )
            )
            continue
        pnp = pnp_by_luid.get(dxgi.luid)
        if pnp is None:
            skips.append(
                Skip(label, "identity could not be matched to a physical Windows device")
            )
            continue
        if not _is_physical_pnp(pnp.instance_id):
            virtual_entries.append((label, dxgi, pnp))
            continue
        key = pnp.instance_id.upper()
        if key not in grouped:
            grouped[key] = []
            group_order.append(key)
            group_pnp[key] = pnp
        elif grouped[key]:
            first = grouped[key][0].index
            skips.append(
                Skip(
                    label,
                    f"same physical adapter as DXGI adapter {first}; counted once",
                )
            )
        grouped[key].append(dxgi)

    physical_models = {
        (entry.vendor_id, entry.device_id, entry.description.casefold())
        for key in group_order
        for entry in grouped[key]
    }
    for label, dxgi, pnp in virtual_entries:
        model = (dxgi.vendor_id, dxgi.device_id, dxgi.description.casefold())
        if model in physical_models:
            skips.append(
                Skip(
                    label,
                    f"display-only alias ({pnp.instance_id}) of the physical "
                    f"{dxgi.description}; that GPU is already counted once",
                )
            )
        else:
            skips.append(
                Skip(
                    label,
                    f"virtual or non-PCI adapter ({pnp.instance_id}), not a physical GPU",
                )
            )

    cuda_by_luid: Dict[Tuple[int, int], CudaDevice] = {}
    cuda_groups: Dict[Tuple[int, int], List[CudaDevice]] = {}
    for device in inventory.cuda:
        if device.node_mask == 0:
            skips.append(
                Skip(
                    f"CUDA device {device.ordinal} ({device.name})",
                    "reported no usable node mask",
                )
            )
            continue
        group = cuda_groups.setdefault(device.luid, [])
        if device not in group:
            group.append(device)
    ambiguous_cuda_luids: Dict[Tuple[int, int], Tuple[CudaDevice, ...]] = {}
    for luid, group in cuda_groups.items():
        if len(group) > 1:
            ambiguous_cuda_luids[luid] = tuple(group)
        else:
            cuda_by_luid[luid] = group[0]
    cuda_ordinal_luids: Dict[int, set] = {}
    for device in cuda_by_luid.values():
        cuda_ordinal_luids.setdefault(device.ordinal, set()).add(device.luid)
    ambiguous_cuda_ordinals = {
        ordinal
        for ordinal, luids in cuda_ordinal_luids.items()
        if len(luids) > 1
    }

    adapters: List[PhysicalAdapter] = []
    matched_cuda: set = set()
    blocked_nvenc: set = set()
    for key in group_order:
        entries = grouped[key]
        first = entries[0]
        pnp = group_pnp[key]
        backend = VENDOR_BACKEND.get(first.vendor_id)
        if backend is None:
            skips.append(
                Skip(
                    f"{first.description} ({pnp.instance_id})",
                    f"vendor 0x{first.vendor_id:04x} is not a supported hardware encoder family",
                )
            )
            continue
        adapter = PhysicalAdapter(
            identity=pnp.instance_id.upper(),
            description=first.description,
            vendor_id=first.vendor_id,
            device_id=first.device_id,
            luid_low=first.luid_low,
            luid_high=first.luid_high,
            dxgi_indices=tuple(item.index for item in entries),
            backend=backend,
            location=pnp.location,
        )
        adapters.append(adapter)
        if backend == BACKEND_NVENC:
            if adapter.luid in ambiguous_cuda_luids:
                devices = ambiguous_cuda_luids[adapter.luid]
                detail = ", ".join(
                    f"#{device.ordinal} {device.name}" for device in devices
                )
                skips.append(
                    Skip(
                        adapter.label(),
                        "ambiguous binding: multiple CUDA devices reported "
                        f"this adapter's LUID ({detail})",
                    )
                )
                blocked_nvenc.add(adapter.identity)
                continue
            cuda = cuda_by_luid.get(adapter.luid)
            if cuda is None:
                skips.append(
                    Skip(
                        adapter.label(),
                        "NVENC requires a positively matched CUDA device; no CUDA device reported this adapter's identity",
                    )
                )
                blocked_nvenc.add(adapter.identity)
            elif cuda.ordinal in ambiguous_cuda_ordinals:
                skips.append(
                    Skip(
                        adapter.label(),
                        f"ambiguous binding: CUDA ordinal {cuda.ordinal} is "
                        "reported for more than one physical adapter",
                    )
                )
                blocked_nvenc.add(adapter.identity)
            else:
                matched_cuda.add(cuda.ordinal)

    for device in inventory.cuda:
        if device.ordinal in matched_cuda:
            continue
        if device.node_mask == 0:
            continue
        if (
            device.luid in ambiguous_cuda_luids
            or device.ordinal in ambiguous_cuda_ordinals
        ):
            continue
        skips.append(
            Skip(
                f"CUDA device {device.ordinal} ({device.name})",
                "did not match a positively identified physical NVIDIA adapter",
            )
        )

    candidates: List[HardwareCandidate] = []
    for adapter in adapters:
        if adapter.backend == BACKEND_NVENC:
            if adapter.identity in blocked_nvenc:
                continue
            cuda = cuda_by_luid.get(adapter.luid)
            if cuda is None:
                continue
        else:
            cuda = None
        for encoder in clip_normalizer.ENCODER_LADDER:
            if encoder.kind not in HARDWARE_KINDS:
                continue
            if KIND_BACKEND.get(encoder.kind) != adapter.backend:
                continue
            binding = _binding_for(adapter, encoder, cuda)
            candidates.append(
                HardwareCandidate(
                    adapter=adapter,
                    encoder=encoder,
                    backend=adapter.backend,
                    binding=binding,
                )
            )

    # Report backend families that have no supporting physical adapter here.
    for backend, vendor in (
        (BACKEND_NVENC, VENDOR_NVIDIA),
        (BACKEND_QSV, VENDOR_INTEL),
        (BACKEND_AMF, VENDOR_AMD),
    ):
        if not any(adapter.vendor_id == vendor for adapter in adapters):
            skips.append(
                Skip(
                    f"{backend} encoders",
                    "no supported physical adapter from that vendor was found; not tried",
                )
            )
    skips.extend(
        (
            Skip("Media Foundation encoders", "outside this build: no proved adapter binding"),
            Skip("Vulkan encoders", "outside this build: no proved adapter binding"),
            Skip("VAAPI encoders", "outside this build: no proved adapter binding"),
        )
    )

    if pin is not None:
        candidates = [
            candidate for candidate in candidates if candidate.encoder.name == pin
        ]
    return HardwarePlan(
        adapters=tuple(adapters),
        candidates=tuple(candidates),
        skips=tuple(skips),
    )


def _binding_for(
    adapter: PhysicalAdapter,
    encoder: clip_normalizer.Encoder,
    cuda: Optional[CudaDevice],
) -> Binding:
    if adapter.backend == BACKEND_NVENC:
        ordinal = cuda.ordinal if cuda is not None else -1
        return Binding(
            backend=BACKEND_NVENC,
            selector=f"-gpu {ordinal}",
            init_arguments=(),
            output_arguments=("-gpu", str(ordinal)),
            dxgi_index=adapter.primary_dxgi_index,
            expected_vendor_id=adapter.vendor_id,
            expected_device_id=adapter.device_id,
            expected_description=adapter.description,
            cuda_ordinal=ordinal,
            cuda_name=cuda.name if cuda is not None else "",
        )
    if adapter.backend == BACKEND_AMF:
        index = adapter.primary_dxgi_index
        return Binding(
            backend=BACKEND_AMF,
            selector=f"d3d11va dx:{index}",
            init_arguments=(
                "-init_hw_device",
                f"d3d11va=dx:{index}",
            ),
            output_arguments=(),
            dxgi_index=index,
            expected_vendor_id=adapter.vendor_id,
            expected_device_id=adapter.device_id,
            expected_description=adapter.description,
        )
    index = adapter.primary_dxgi_index
    return Binding(
        backend=BACKEND_QSV,
        selector=f"qsv child_device {index}",
        init_arguments=(
            "-init_hw_device",
            f"qsv=qs:hw,child_device={index},child_device_type=d3d11va",
        ),
        output_arguments=("-dual_gfx", "0"),
        dxgi_index=index,
        expected_vendor_id=adapter.vendor_id,
        expected_device_id=adapter.device_id,
        expected_description=adapter.description,
    )


# ---------------------------------------------------------------------------
# The cleanup recipe and target
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Recipe:
    """Every output setting a hardware target proved for one codec family."""

    family: str
    encoder_name: str
    video_arguments: Tuple[str, ...]
    picture_chain: str
    audio_chain: str
    pixel_format: str
    audio_codec: str
    audio_bitrate: str
    frame_rate: int
    metadata_flags: str
    probe_seconds: str
    expected_picture_frames: int
    box_width: int
    box_height: int

    @property
    def digest(self) -> str:
        payload = "|".join(
            (
                self.family,
                self.encoder_name,
                "\x1f".join(self.video_arguments),
                self.picture_chain,
                self.audio_chain,
                self.pixel_format,
                self.audio_codec,
                self.audio_bitrate,
                str(self.frame_rate),
                self.metadata_flags,
                self.probe_seconds,
                str(self.expected_picture_frames),
                f"{self.box_width}x{self.box_height}",
            )
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def recipe_for(
    encoder: clip_normalizer.Encoder,
    box: Optional[clip_normalizer.PictureShape] = None,
) -> Recipe:
    """Return the exact cleanup picture recipe for *encoder* and *box*."""
    target_box = box or clip_normalizer.LANDSCAPE
    seconds = clip_normalizer.CAPABILITY_SECONDS
    expected = int(round(float(seconds) * clip_normalizer.TARGET_FRAME_RATE))
    return Recipe(
        family=encoder.family,
        encoder_name=encoder.name,
        video_arguments=tuple(encoder.video_arguments()),
        picture_chain=clip_normalizer.picture_chain(target_box),
        audio_chain=clip_normalizer.AUDIO_NORMALIZER,
        pixel_format=clip_normalizer.TARGET_PIXEL_FORMAT,
        audio_codec=clip_normalizer.TARGET_AUDIO_CODEC,
        audio_bitrate=clip_normalizer.TARGET_AUDIO_BITRATE,
        frame_rate=clip_normalizer.TARGET_FRAME_RATE,
        metadata_flags=clip_normalizer.METADATA_FLAGS,
        probe_seconds=str(seconds),
        expected_picture_frames=expected,
        box_width=target_box.width,
        box_height=target_box.height,
    )


@dataclass(frozen=True)
class HardwareTarget:
    """A proved device/backend/selector/codec/recipe combination."""

    adapter: PhysicalAdapter
    encoder: clip_normalizer.Encoder
    backend: str
    binding: Binding
    recipe: Recipe
    tool_path: str = ""

    @property
    def codec_family(self) -> str:
        return self.encoder.family

    def init_arguments(self) -> Tuple[str, ...]:
        """Arguments placed before every input in a writing command."""
        return self.binding.init_arguments

    def output_arguments(self) -> Tuple[str, ...]:
        """Resource-binding arguments placed in the output scope."""
        return self.binding.output_arguments

    def video_arguments(self) -> Tuple[str, ...]:
        """The frozen video encoder block plus the explicit output binding."""
        return self.recipe.video_arguments + self.binding.output_arguments

    def label(self) -> str:
        return (
            f"{self.adapter.description} via {self.backend} "
            f"({self.encoder.name}, {self.binding.selector})"
        )


BINDING_REVISION = "physical-pnp-luid-v1"
PRODUCTION_RECIPE_REVISION = "cleanup-normalize-recipe-v1"


def production_recipe_contract(target: HardwareTarget) -> dict:
    """Return the canonical, versioned production recipe contract for *target*.

    Paths, scratch names, the benchmark fixture's source bytes and the source
    clip's creation time are typed placeholders or allowed source-dependent
    values.  Only invariant output geometry/fit, timing, filters, codec, audio,
    mux and explicit binding rules enter the identity.
    """
    recipe = target.recipe
    box = clip_normalizer.PictureShape(recipe.box_width, recipe.box_height)
    if target.backend == BACKEND_NVENC:
        binding_template = {
            "backend": target.backend,
            "selector_kind": "cuda_ordinal",
            "init_arguments": [],
            "output_arguments": ["-gpu", "<cuda_ordinal>"],
        }
    elif target.backend == BACKEND_AMF:
        binding_template = {
            "backend": target.backend,
            "selector_kind": "dxgi_adapter",
            "init_arguments": [
                "-init_hw_device",
                "d3d11va=dx:<dxgi_adapter>",
            ],
            "output_arguments": [],
        }
    else:
        binding_template = {
            "backend": target.backend,
            "selector_kind": "qsv_child_device",
            "init_arguments": [
                "-init_hw_device",
                "qsv=qs:hw,child_device=<dxgi_adapter>,"
                "child_device_type=d3d11va",
            ],
            "output_arguments": ["-dual_gfx", "0"],
        }
    return {
        "revision": PRODUCTION_RECIPE_REVISION,
        "route": "normalize_single_clip",
        "box": {
            "width": recipe.box_width,
            "height": recipe.box_height,
            "fitting": clip_normalizer.fitting_mode(box),
        },
        "picture": {
            "chain": recipe.picture_chain,
            "pixel_format": recipe.pixel_format,
            "frame_rate": recipe.frame_rate,
            "clock": "fps_30_setpts_zero",
        },
        "video": {
            "encoder": recipe.encoder_name,
            "arguments": list(recipe.video_arguments),
            "family": recipe.family,
        },
        "binding": binding_template,
        "audio": {
            "chain": recipe.audio_chain,
            "codec": recipe.audio_codec,
            "bitrate": recipe.audio_bitrate,
            "sample_rate": clip_normalizer.TARGET_AUDIO_SAMPLE_RATE,
            "channels": clip_normalizer.TARGET_AUDIO_CHANNELS,
        },
        "mux": {
            "container": clip_normalizer.TARGET_CONTAINER,
            "metadata_flags": recipe.metadata_flags,
        },
        "paths": {
            "input": "<input_clip>",
            "output": "<output_path>",
            "creation_time": "<creation_time>",
        },
        "allowed_source_values": [
            "input_clip",
            "output_path",
            "creation_time",
        ],
    }


def production_recipe_digest(target: HardwareTarget) -> str:
    """Return the lowercase SHA-256 digest of the canonical recipe contract."""
    payload = json.dumps(
        production_recipe_contract(target),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _contiguous_refusal(parts: Sequence[str], block: Tuple[str, ...]) -> bool:
    if not block:
        return True
    width = len(block)
    for index in range(0, len(parts) - width + 1):
        if tuple(parts[index : index + width]) == block:
            return True
    return False


def _ordinary_audio_filter(text: str) -> bool:
    """True only for the canonical normalizer or the ordinary sound-length chain."""
    if text == clip_normalizer.AUDIO_NORMALIZER:
        return True
    number = r"[0-9]+(?:\.[0-9]+)?"
    pattern = (
        re.escape(clip_normalizer.AUDIO_NORMALIZER)
        + ","
        + re.escape(clip_normalizer.SOUND_GAP_FILL)
        + rf",apad=whole_dur=({number}),atrim=end=\1,"
        + r"asetpts=STARTPTS\+N/SR/TB"
    )
    return re.fullmatch(pattern, text) is not None


def _option_values(parts: Sequence[str], name: str) -> List[str]:
    found: List[str] = []
    for index, token in enumerate(parts):
        if token == name and index + 1 < len(parts):
            found.append(parts[index + 1])
    return found


def production_command_problem(target: HardwareTarget, command: Sequence[str]) -> str:
    """Return why *command* is not the exact canonical production recipe.

    The v1 target proves one ordinary Cleanup picture-writing template: one
    input, the canonical picture chain for its Day Box, the ordinary sound
    chain, the exact encoder arguments and explicit binding, the contract
    audio/pixel/mux settings, and no repair or alternate sound/encode branch.
    Naming the same Box or encoder is not enough.
    """
    recipe = getattr(target, "recipe", None)
    if recipe is None:
        return "the approved target carries no production recipe"
    box = clip_normalizer.PictureShape(recipe.box_width, recipe.box_height)
    expected_recipe = recipe_for(target.encoder, box)
    if recipe.digest != expected_recipe.digest:
        return (
            "the approved target's recipe does not match the canonical "
            "production recipe for its encoder and Day Box"
        )
    contract = production_recipe_contract(target)
    if contract.get("revision") != PRODUCTION_RECIPE_REVISION:
        return "the production recipe contract revision is not current"
    if recipe.encoder_name != target.encoder.name:
        return "the approved target's recipe names another encoder"
    parts = [str(part) for part in command]
    if not parts:
        return "the video command is empty"

    # Only the ordinary one-input builder template is covered. A synthetic
    # black-picture or silent-sound input is a different route.
    if any(token in ("lavfi", "anullsrc", "color=c=black") for token in parts):
        return "the video command uses a synthetic input or repair route the approved target does not cover"
    if parts.count("-i") != 1:
        return "the video command does not take exactly one ordinary source input"

    initial = tuple(str(part) for part in target.init_arguments())
    first_input = parts.index("-i")
    if initial and not _contiguous_refusal(parts[:first_input], initial):
        return "the video command is missing the approved physical binding arguments before its input"
    video_arguments = tuple(str(part) for part in target.video_arguments())
    if not video_arguments:
        return "the approved target carries no video encoder arguments"
    if not _contiguous_refusal(parts[first_input + 1 :], video_arguments):
        return "the video command does not carry the exact approved encoder and binding argument template"

    encoders: List[str] = []
    for index, token in enumerate(parts):
        if token == "-c:v" or token.startswith("-c:v:"):
            if index + 1 >= len(parts):
                return "the video command has no encoder value"
            encoders.append(parts[index + 1])
    if encoders != [recipe.encoder_name]:
        return (
            f"the command's encoder '{encoders[0] if encoders else ''}' is not "
            f"the latched approved encoder '{recipe.encoder_name}'"
        )

    # Reject option names outside the ordinary production template.
    allowed_keys = {
        "-hide_banner", "-nostdin", "-v", "-y", "-i", "-filter_complex",
        "-map", "-af", "-pix_fmt", "-fps_mode", "-c:v", "-c:v:0",
        "-c:a", "-b:a", "-movflags", "-metadata", "-map_metadata",
        "-reinit_filter:v:0",
    }
    for part in video_arguments + initial:
        if part.startswith("-") and len(part) > 1:
            allowed_keys.add(part)
    for part in parts[1:]:
        if part.startswith("-") and part not in allowed_keys:
            # Negative numeric values do not occur in ordinary args; anything
            # else is an unapproved flag.
            try:
                float(part)
            except ValueError:
                return f"the video command carries an unapproved argument '{part}'"

    if _option_values(parts, "-pix_fmt") != [str(contract["picture"]["pixel_format"])]:
        return "the video command's pixel format is not the approved production pixel format"
    if _option_values(parts, "-c:a") != [str(contract["audio"]["codec"])]:
        return "the video command's sound codec is not the approved production sound setting"
    if _option_values(parts, "-b:a") != [str(contract["audio"]["bitrate"])]:
        return "the video command's sound bitrate is not the approved production sound setting"
    allowed_flags = {
        str(contract["mux"]["metadata_flags"]),
        clip_normalizer.FINISHED_METADATA_FLAGS,
    }
    movflags = _option_values(parts, "-movflags")
    if len(movflags) != 1 or movflags[0] not in allowed_flags:
        return "the video command's container flags are not the approved production mux template"
    metadata = _option_values(parts, "-metadata")
    if len(metadata) != 1 or not metadata[0].startswith("creation_time="):
        return "the video command does not stamp the approved creation time metadata"
    if _option_values(parts, "-map_metadata") not in ([], ["0"]):
        return "the video command carries an unapproved metadata copy option"

    graphs = _option_values(parts, "-filter_complex")
    if len(graphs) != 1:
        return "the video command does not carry one canonical picture filter graph"
    graph = graphs[0]
    chain = str(contract["picture"]["chain"])
    retimed_chain = clip_normalizer.retimed_picture_chain(box)
    single = re.fullmatch(
        r"\[0:v\]"
        + re.escape(chain)
        + r"\[v\];\[([01]):a\](?P<audio>.+)\[a\]",
        graph,
    )
    copy = re.fullmatch(
        r"\[0:v\]"
        + re.escape(chain)
        + r"\[v0\];\[([01]):a\](?P<audio>.+)\[a0\];"
        + r"\[v0\]concat=n=1:v=1:a=0\[v\];"
        + r"\[a0\]concat=n=1:v=0:a=1\[a\]",
        graph,
    )
    retimed = graph == f"[0:v]{retimed_chain}[v]"
    if retimed:
        if _option_values(parts, "-fps_mode") != ["passthrough"]:
            return "the re-timed video command does not carry the approved frame-rate passthrough template"
        if _option_values(parts, "-reinit_filter:v:0") != ["0"]:
            return "the re-timed video command is missing the approved filter reinit option"
        af = _option_values(parts, "-af")
        if len(af) != 1 or not _ordinary_audio_filter(af[0]):
            return "the re-timed video command uses a sound or encode branch the approved target did not cover"
        maps = _option_values(parts, "-map")
        if sorted(maps) != ["0:a:0", "[v]"]:
            return "the re-timed video command's stream mapping is not the approved production template"
        return ""
    match = single or copy
    if match is None:
        return "the picture filter graph is not the approved production template for this Day Box"
    if match.group(1) != "0":
        return "the video command uses an alternate sound input branch the approved target did not cover"
    if not _ordinary_audio_filter(match.group("audio")):
        return "the video command uses a sound or repair filter branch the approved target did not cover"
    maps = _option_values(parts, "-map")
    if sorted(maps) != ["[a]", "[v]"]:
        return "the video command's stream mapping is not the approved production template"
    if _option_values(parts, "-af"):
        return "the video command carries an unapproved separate sound filter branch"
    return ""


def target_box_matches(
    target: HardwareTarget, box: Optional[clip_normalizer.PictureShape]
) -> bool:
    """Return True when *target* proved the recipe for this Day Box."""
    if box is None:
        return True
    return (
        target.recipe.box_width == box.width
        and target.recipe.box_height == box.height
    )


def _busy_keys(busy: Sequence) -> set:
    keys = set()
    for item in busy:
        if isinstance(item, HardwareTarget):
            keys.add((item.adapter.identity, item.encoder.name, item.binding.selector))
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            keys.add(tuple(item))
        else:
            keys.add(item)
    return keys


def _target_busy(target: HardwareTarget, busy_keys: set) -> bool:
    full = (target.adapter.identity, target.encoder.name, target.binding.selector)
    return (
        target in busy_keys
        or full in busy_keys
        or (target.adapter.identity, target.encoder.name) in busy_keys
        or target.encoder.name in busy_keys
    )


def select_target(
    readiness: HardwareReadiness,
    pin: Optional[str] = None,
    busy: Sequence = (),
) -> Optional[HardwareTarget]:
    """Choose one proved target, preferring H.265 over H.264 when both are idle.

    The exact pin is a filter, never a rename: no target of another encoder is
    ever returned for a pinned run. Ties keep the stable run-local adapter order
    the probe reported.
    """
    if not readiness.ready:
        return None
    busy_keys = _busy_keys(busy)
    candidates = [target for target in readiness.targets if not _target_busy(target, busy_keys)]
    if pin is not None:
        candidates = [target for target in candidates if target.encoder.name == pin]
    if not candidates:
        return None

    def order(item):
        index, target = item
        family_rank = 0 if target.codec_family == clip_normalizer.FAMILY_H265 else 1
        return (family_rank, index)

    return min(enumerate(candidates), key=order)[1]


def same_binding_target(
    targets: Sequence[HardwareTarget], wanted: HardwareTarget
) -> Optional[HardwareTarget]:
    """Return the target with *wanted*'s exact adapter/encoder/selector, if proved."""
    for target in targets:
        if (
            target.adapter.identity == wanted.adapter.identity
            and target.adapter.luid == wanted.adapter.luid
            and target.encoder.name == wanted.encoder.name
            and target.binding.selector == wanted.binding.selector
        ):
            return target
    return None


# ---------------------------------------------------------------------------
# Bounded command runner
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CommandOutcome:
    return_code: int
    output: str
    feed_complete: bool = True
    timed_out: bool = False
    start_error: str = ""


def run_command(
    command: Sequence[str],
    timeout: float = PROBE_TIMEOUT_SECONDS,
    *,
    spawn: Optional[Callable] = None,
) -> CommandOutcome:
    """Run one short command with a hard timeout and bounded retained output."""
    try:
        if spawn is not None:
            process = spawn(
                list(command),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
        else:
            process = subprocess.Popen(
                list(command),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    except OSError as error:
        return CommandOutcome(
            return_code=-1,
            output="",
            feed_complete=False,
            start_error=str(error),
        )
    collected = bytearray()

    def drain() -> None:
        stream = process.stdout
        if stream is None:
            return
        read_chunk = getattr(stream, "read1", None) or stream.read
        try:
            while True:
                chunk = read_chunk(8192)
                if not chunk:
                    break
                room = MAX_COMMAND_OUTPUT_BYTES - len(collected)
                if room > 0:
                    collected.extend(chunk[:room])
        except (OSError, ValueError):
            return
        finally:
            try:
                stream.close()
            except Exception:
                pass

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    timed_out = False
    try:
        return_code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            process.kill()
        except Exception:
            pass
        try:
            return_code = process.wait(timeout=5.0)
        except Exception:
            return_code = -1
    reader.join(timeout=5.0)
    output = bytes(collected).decode("utf-8", "replace")
    return CommandOutcome(
        return_code=return_code,
        output=output,
        feed_complete=not timed_out,
        timed_out=timed_out,
    )


# ---------------------------------------------------------------------------
# Probe command construction and independent verification
# ---------------------------------------------------------------------------

PROBE_VIDEO_SOURCE = "color=c=black:s=640x360:r=30"


def build_probe_command(
    tool_path: str,
    candidate: HardwareCandidate,
    recipe: Recipe,
    output_path: str,
) -> List[str]:
    """Build one disposable hardware probe using the actual cleanup recipe."""
    moment = clip_normalizer.format_creation_time(
        clip_normalizer.CAPABILITY_CREATION_TIME
    )
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "verbose",
        "-y",
        *candidate.binding.init_arguments,
        "-f", "lavfi",
        "-i", PROBE_VIDEO_SOURCE,
        "-f", "lavfi",
        "-i", clip_normalizer.CAPABILITY_AUDIO_SOURCE,
        "-t", recipe.probe_seconds,
        "-filter_complex",
        f"[0:v]{recipe.picture_chain}[v];[1:a]{recipe.audio_chain}[a]",
        "-map", "[v]",
        "-map", "[a]",
        *recipe.video_arguments,
        *candidate.binding.output_arguments,
        "-pix_fmt", recipe.pixel_format,
        "-c:a", recipe.audio_codec,
        "-b:a", recipe.audio_bitrate,
        "-movflags", recipe.metadata_flags,
        "-metadata", f"creation_time={moment}",
        output_path,
    ]


def build_picture_decode_command(tool_path: str, path: str) -> List[str]:
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "error",
        "-xerror",
        "-nostats",
        "-progress", "pipe:1",
        "-i", path,
        "-map", "0:v:0",
        "-f", "null",
        "-",
    ]


def build_sound_decode_command(tool_path: str, path: str) -> List[str]:
    return [
        tool_path,
        "-hide_banner",
        "-nostdin",
        "-v", "error",
        "-xerror",
        "-nostats",
        "-progress", "pipe:1",
        "-i", path,
        "-map", "0:a:0",
        "-vn",
        "-f", "null",
        "-",
    ]


_GPU_LINE = re.compile(r"GPU\s+#(\d+)\s*-\s*<([^>]+)>", re.IGNORECASE)
_SELECTING_ADAPTER = re.compile(r"Selecting d3d11va adapter\s+(\d+)", re.IGNORECASE)
_USING_DEVICE = re.compile(
    r"Using device\s+([0-9A-Fa-f]{4}):([0-9A-Fa-f]{4})\s*\(([^)]*)\)",
    re.IGNORECASE,
)
_USING_CONTEXT = re.compile(
    r"Using device\s+\S+\s+\(type\s+d3d11va\)\s+with\s+(\S+)\s+encoder",
    re.IGNORECASE,
)


def _normal_words(text: str) -> str:
    return " ".join(str(text).split()).strip().lower()


def binding_problem(
    candidate: HardwareCandidate, output: str
) -> Optional[str]:
    """Return why *output* does not positively prove the expected binding."""
    binding = candidate.binding
    if binding.backend == BACKEND_NVENC:
        matches = _GPU_LINE.findall(output)
        expected_name = _normal_words(binding.cuda_name or binding.expected_description)
        for ordinal_text, name in matches:
            if int(ordinal_text) == binding.cuda_ordinal and _normal_words(name) == expected_name:
                return None
        seen = ", ".join(
            f"GPU #{ordinal} <{name}>" for ordinal, name in matches
        ) or "no GPU line"
        return (
            f"binding was not proved: expected CUDA GPU #{binding.cuda_ordinal} "
            f"<{binding.cuda_name or binding.expected_description}>, saw {seen}"
        )

    selected = [int(value) for value in _SELECTING_ADAPTER.findall(output)]
    if binding.dxgi_index not in selected:
        seen = ", ".join(str(value) for value in selected) or "no adapter selection line"
        return (
            f"binding was not proved: expected DXGI adapter {binding.dxgi_index}, "
            f"saw {seen}"
        )
    using = _USING_DEVICE.findall(output)
    expected_vendor = f"{binding.expected_vendor_id:04x}"
    expected_device = f"{binding.expected_device_id:04x}"
    expected_desc = _normal_words(binding.expected_description)
    for vendor, device, description in using:
        if (
            vendor.lower() == expected_vendor
            and device.lower() == expected_device
            and _normal_words(description) == expected_desc
        ):
            break
    else:
        seen = ", ".join(
            f"{vendor}:{device} ({description})"
            for vendor, device, description in using
        ) or "no device line"
        return (
            "binding was not proved: expected device "
            f"{expected_vendor}:{expected_device} ({binding.expected_description}), "
            f"saw {seen}"
        )
    if binding.backend == BACKEND_AMF:
        contexts = [value.lower() for value in _USING_CONTEXT.findall(output)]
        if candidate.encoder.name.lower() not in contexts:
            return (
                "binding was not proved: the AMF encoder did not report using the "
                f"explicit D3D11 device with {candidate.encoder.name}"
            )
    return None


def _last_error_line(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines:
        return "no diagnostic text"
    joined = " | ".join(lines[-3:])
    return clip_normalizer.bounded_capture.bounded_text(joined, 400)


def _busy_diagnosis(output: str) -> bool:
    lowered = output.lower()
    patterns = (
        "device busy",
        "device is busy",
        "device_busy",
        "session busy",
        "session is busy",
        "session_busy",
        "resource busy",
        "resource is busy",
        "mfx_err_device_busy",
        "in use by another",
        "out of sessions",
        "session limit",
    )
    return any(pattern in lowered for pattern in patterns)


# Runtime fault classification.  Only clearly target-specific initialization or
# encoding failures may quarantine a target and earn a whole-group replacement.
# Ambiguous input, proof, disk and publication failures deliberately match
# nothing here and keep the ordinary safe refusal rules.
_DISK_FAILURE_MARKERS = (
    "no space left on device",
    "disk full",
    "not enough space",
    "insufficient disk",
)
_ADAPTER_FAILURE_MARKERS = (
    "no nvenc capable devices found",
    "nvenc capable devices found",
    "cannot load nvcuda",
    "failed to load nvcuda",
    "nvcuda.dll",
    "minimum required nvidia driver",
    "driver does not support",
    "device not found",
    "no such device",
    "device removed",
    "dxgi_error_device_removed",
    "dxgi_error_device_hung",
    "device creation failed",
    "failed to create device",
    "failed to initialize device",
    "failed to initialise device",
    "device initialization failed",
    "device initialisation failed",
    "amf initialisation failed",
    "amf initialization failed",
    "failed to initialise vaapi",
    "failed to initialize vaapi",
    "hw device init failed",
    "hardware device init failed",
    "cannot initialize hardware",
    "cannot initialise hardware",
    "adapter lost",
    "adapter not found",
    "adapter unavailable",
    "gpu lost",
    "gpu removed",
    "gpu not found",
    "gpu unavailable",
    "failed to open the hardware device",
    "error opening hardware device",
    "mfx_err_device_failed",
    "mfx_err_device_lost",
)
_CODEC_FAILURE_MARKERS = (
    "unsupported profile",
    "profile not supported",
    "profile is not supported",
    "unsupported codec",
    "codec not supported",
    "codec is not supported",
    "unknown encoder",
    "encoder not found",
    "no such encoder",
    "unsupported pixel format",
    "pixel format not supported",
    "pixel format is not supported",
    "unsupported option",
    "option not found",
    "error setting option",
    "failed to set option",
    "unrecognized option",
    "preset not supported",
    "unsupported preset",
    "profile unknown",
    "invalid profile",
    "error while opening encoder",
    "error opening encoder",
    "failed to open encoder",
    "encoder initialization failed",
    "encoder initialisation failed",
    "unsupported encoder",
)


def busy_diagnosis(output: str) -> bool:
    """Return True for an explicitly diagnosed external busy target."""
    return _busy_diagnosis(str(output or ""))


def classify_runtime_failure(output: str) -> str:
    """Classify a failed hardware encode: busy, adapter, codec, or ''.

    Empty means the failure is not clearly target-specific (or is a disk
    failure) and must not authorize a target switch.
    """
    lowered = str(output or "").lower()
    if any(marker in lowered for marker in _DISK_FAILURE_MARKERS):
        return ""
    if _busy_diagnosis(lowered):
        return "busy"
    if any(marker in lowered for marker in _ADAPTER_FAILURE_MARKERS):
        return "adapter"
    if any(marker in lowered for marker in _CODEC_FAILURE_MARKERS):
        return "codec"
    return ""


def target_words(target) -> str:
    """Return one unambiguous plain label for a proved target."""
    adapter = getattr(target, "adapter", None)
    encoder = getattr(target, "encoder", None)
    binding = getattr(target, "binding", None)
    if adapter is None or encoder is None or binding is None:
        return getattr(target, "label", lambda: str(target))()
    return (
        f"{adapter.description} [{adapter.identity}] via "
        f"{getattr(target, 'backend', '')} ({getattr(encoder, 'name', encoder)}, "
        f"{binding.selector})"
    )


def _progress_values(output: str) -> Tuple[Optional[int], Optional[int]]:
    frames: Optional[int] = None
    microseconds: Optional[int] = None
    for line in output.splitlines():
        key, separator, value = line.partition("=")
        if not separator:
            continue
        key = key.strip()
        value = value.strip()
        if key == "frame" and value.isdigit():
            frames = int(value)
        elif key == "out_time_us" and value.isdigit():
            microseconds = int(value)
    return frames, microseconds


# ---------------------------------------------------------------------------
# Probe orchestration and invocation-local verdict cache
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ProbeVerdict:
    target: Optional[HardwareTarget]
    failure: str = ""
    busy: bool = False
    timed_out: bool = False


@dataclass(frozen=True)
class HardwareReadiness:
    """Structured readiness answer plus the lines the check report prints."""

    ready: bool
    targets: Tuple[HardwareTarget, ...]
    eligible: Tuple[HardwareCandidate, ...]
    skips: Tuple[Skip, ...]
    failures: Tuple[Skip, ...]
    report: Tuple[str, ...]
    problem: str
    recording_reason: str = ""
    recording_ready: bool = False
    tool_problem: bool = False
    tool_identity: str = ""

    def report_lines(self) -> Tuple[str, ...]:
        return self.report


def _first_nonblank(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped.split(" Copyright", 1)[0].strip()
    return ""


def _describe_adapters(items: Sequence[Tuple[PhysicalAdapter, Sequence[str]]]) -> str:
    if not items:
        return "none"
    parts = []
    for adapter, encoders in items:
        where = f", {adapter.location}" if adapter.location else ""
        names = ", ".join(encoders)
        parts.append(f"{adapter.description} via {adapter.backend}{where}: {names}")
    return "; ".join(parts)


def _group_encoders(
    pairs: Sequence[Tuple[PhysicalAdapter, str]]
) -> List[Tuple[PhysicalAdapter, List[str]]]:
    grouped: Dict[str, Tuple[PhysicalAdapter, List[str]]] = {}
    order: List[str] = []
    for adapter, name in pairs:
        key = f"{adapter.identity}|{adapter.backend}"
        if key not in grouped:
            grouped[key] = (adapter, [])
            order.append(key)
        if name not in grouped[key][1]:
            grouped[key][1].append(name)
    return [grouped[key] for key in order]


class HardwareProbe:
    """Discover physical adapters and prove hardware targets for this invocation."""

    def __init__(
        self,
        tool_path: str = clip_normalizer.DEFAULT_VIDEO_TOOL,
        *,
        runner: Optional[Callable[[Sequence[str], float], CommandOutcome]] = None,
        discover: Optional[Callable[[], RawInventory]] = None,
        sleep: Optional[Callable[[float], None]] = None,
        executable_identity: Optional[Callable[[str], str]] = None,
        work_dir: Optional[str] = None,
        supervisor: Optional[object] = None,
    ) -> None:
        self.tool_path = tool_path
        self._supervisor = supervisor
        self._spawn = getattr(supervisor, "spawn", None) if supervisor is not None else None
        if runner is None:
            self._runner = self._default_runner
        else:
            self._runner = runner
        self._discover = discover or discover_inventory
        self._sleep = sleep or time.sleep
        self._executable_identity = executable_identity or default_executable_identity
        self._work_dir = work_dir
        # Verdicts are kept for this invocation only, keyed on the physical
        # adapter, executable identity, recipe and explicit binding.
        self._cache: Dict[Tuple, ProbeVerdict] = {}
        # One bounded busy re-probe per target for this invocation, shared by
        # startup readiness and runtime retry decisions.
        self._busy_reprobed: set = set()
        self._lock = threading.RLock()
        self._busy_lock = self._lock
        self._adapter_locks: Dict[str, threading.Lock] = {}

    def _default_runner(self, command: Sequence[str], timeout: float) -> CommandOutcome:
        return run_command(command, timeout=timeout, spawn=self._spawn)

    def _adapter_lock(self, adapter_identity: str) -> threading.Lock:
        with self._lock:
            lock = self._adapter_locks.get(adapter_identity)
            if lock is None:
                lock = threading.Lock()
                self._adapter_locks[adapter_identity] = lock
            return lock

    def _stopping(self) -> bool:
        if self._supervisor is None:
            return False
        try:
            return bool(getattr(self._supervisor, "stopping", False))
        except Exception:
            return False

    def _cooldown(self, seconds: float, stop_event=None) -> bool:
        """Wait the fixed cooldown; return False when stopped before it ends."""
        if stop_event is None:
            if self._stopping():
                return False
            self._sleep(seconds)
            return True
        remaining = float(seconds)
        while remaining > 0:
            if stop_event.is_set() or self._stopping():
                return False
            step = min(remaining, 0.25)
            self._sleep(step)
            remaining -= step
        return not (stop_event.is_set() or self._stopping())

    def _run(self, command: Sequence[str]) -> CommandOutcome:
        try:
            return self._runner(command, PROBE_TIMEOUT_SECONDS)
        except OSError as error:
            return CommandOutcome(
                return_code=-1,
                output="",
                feed_complete=False,
                start_error=str(error),
            )

    def _tool_problem(self) -> Tuple[str, str]:
        outcome = self._run([self.tool_path, "-hide_banner", "-version"])
        if outcome.timed_out:
            return "", f"the recording tool '{self.tool_path}' timed out after 30 seconds"
        if outcome.start_error:
            return "", (
                f"the recording tool '{self.tool_path}' could not be started "
                f"({clip_normalizer.bounded_capture.bounded_text(outcome.start_error)})"
            )
        identity = _first_nonblank(outcome.output)
        if outcome.return_code != 0 or not identity or not outcome.feed_complete:
            detail = _last_error_line(outcome.output)
            return identity, (
                f"the recording tool '{self.tool_path}' did not identify itself "
                f"(status {outcome.return_code}): {detail}"
            )
        return identity, ""

    def _cache_key(
        self,
        candidate: HardwareCandidate,
        recipe: Recipe,
        executable_identity: str,
    ) -> Tuple:
        adapter = candidate.adapter
        return (
            adapter.identity,
            adapter.luid,
            executable_identity,
            recipe.digest,
            candidate.encoder.name,
            candidate.binding.selector,
        )

    def _probe_target(
        self,
        candidate: HardwareCandidate,
        recipe: Recipe,
        executable_identity: str,
    ) -> ProbeVerdict:
        key = self._cache_key(candidate, recipe, executable_identity)
        adapter_lock = self._adapter_lock(candidate.adapter.identity)
        with adapter_lock:
            with self._lock:
                cached = self._cache.get(key)
            if cached is not None:
                return cached
            verdict = self._measure(candidate, recipe)
            with self._lock:
                self._cache[key] = verdict
            return verdict

    def _measure(self, candidate: HardwareCandidate, recipe: Recipe) -> ProbeVerdict:
        base = self._work_dir or tempfile.gettempdir()
        try:
            folder = tempfile.mkdtemp(prefix="hardware-probe-", dir=base)
        except OSError as error:
            return ProbeVerdict(
                target=None,
                failure=f"could not create a disposable probe folder: {error}",
            )
        output_path = os.path.join(folder, "probe.mp4")
        try:
            command = build_probe_command(
                self.tool_path, candidate, recipe, output_path
            )
            outcome = self._run(command)
            if outcome.timed_out:
                return ProbeVerdict(
                    target=None,
                    failure="the probe timed out after 30 seconds",
                    timed_out=True,
                )
            if outcome.start_error:
                return ProbeVerdict(
                    target=None,
                    failure=(
                        "the recording tool could not be started: "
                        f"{clip_normalizer.bounded_capture.bounded_text(outcome.start_error)}"
                    ),
                )
            if outcome.return_code != 0:
                detail = _last_error_line(outcome.output)
                busy = _busy_diagnosis(outcome.output)
                return ProbeVerdict(
                    target=None,
                    failure=f"the probe failed with status {outcome.return_code}: {detail}",
                    busy=busy,
                )
            if not os.path.isfile(output_path) or os.path.getsize(output_path) <= 0:
                return ProbeVerdict(
                    target=None,
                    failure="the probe reported success but wrote no disposable MP4",
                )
            problem = binding_problem(candidate, outcome.output)
            if problem is not None:
                return ProbeVerdict(target=None, failure=problem)
            problem = self._verify_output(candidate, recipe, output_path)
            if problem is not None:
                return ProbeVerdict(target=None, failure=problem)
            return ProbeVerdict(
                target=HardwareTarget(
                    adapter=candidate.adapter,
                    encoder=candidate.encoder,
                    backend=candidate.backend,
                    binding=candidate.binding,
                    recipe=recipe,
                    tool_path=self.tool_path,
                )
            )
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def _verify_output(
        self,
        candidate: HardwareCandidate,
        recipe: Recipe,
        path: str,
    ) -> Optional[str]:
        picture = self._run(build_picture_decode_command(self.tool_path, path))
        if picture.timed_out:
            return "the picture verification timed out after 30 seconds"
        if picture.return_code != 0 or not picture.feed_complete:
            return (
                "the test Clip did not decode cleanly "
                f"(status {picture.return_code}): {_last_error_line(picture.output)}"
            )
        frames, _ = _progress_values(picture.output)
        if frames is None:
            return "the picture decode reported no frame count"
        if frames != recipe.expected_picture_frames:
            return (
                f"the test Clip held {frames} picture frames, expected "
                f"{recipe.expected_picture_frames}"
            )
        sound = self._run(build_sound_decode_command(self.tool_path, path))
        if sound.timed_out:
            return "the sound verification timed out after 30 seconds"
        if sound.return_code != 0 or not sound.feed_complete:
            return (
                "the test Clip did not decode sound cleanly "
                f"(status {sound.return_code}): {_last_error_line(sound.output)}"
            )
        _sound_frames, sound_us = _progress_values(sound.output)
        if not sound_us or sound_us <= 0:
            return "the test Clip held no decodable sound"
        return None

    def reprobe_busy(
        self,
        target: HardwareTarget,
        box: Optional[clip_normalizer.PictureShape] = None,
        *,
        stop_event=None,
    ) -> Optional[HardwareTarget]:
        """Spend this target's one runtime busy re-probe after the cooldown.

        Returns the re-proved target when it works, or ``None`` when the
        allowance was already used or the target is still busy/broken.
        A set *stop_event* makes the cooldown wait and the probe itself
        cancellable, and no verdict is cached after a stop.
        """
        if not isinstance(target, HardwareTarget):
            return None
        recipe = recipe_for(target.encoder, box) if box is not None else target.recipe
        candidate = HardwareCandidate(
            adapter=target.adapter,
            encoder=target.encoder,
            backend=target.backend,
            binding=target.binding,
        )
        executable_identity = self._executable_identity(self.tool_path)
        key = self._cache_key(candidate, recipe, executable_identity)
        with self._lock:
            if key in self._busy_reprobed:
                return None
            self._busy_reprobed.add(key)
        if not self._cooldown(BUSY_COOLDOWN_SECONDS, stop_event):
            return None
        if stop_event is not None and stop_event.is_set():
            return None
        adapter_lock = self._adapter_lock(candidate.adapter.identity)
        with adapter_lock:
            if stop_event is not None and stop_event.is_set():
                return None
            verdict = self._measure(candidate, recipe)
        if stop_event is not None and stop_event.is_set():
            return None
        if verdict.target is not None:
            with self._lock:
                self._cache[key] = verdict
            return verdict.target
        reason = verdict.failure
        if verdict.busy:
            reason = f"{reason} (still busy after one 30-second re-probe)"
        final = ProbeVerdict(
            target=None,
            failure=reason,
            busy=False,
            timed_out=verdict.timed_out,
        )
        with self._lock:
            if stop_event is None or not stop_event.is_set():
                self._cache[key] = final
        return None

    def check(
        self,
        pin: Optional[str] = None,
        box: Optional[clip_normalizer.PictureShape] = None,
    ) -> HardwareReadiness:
        """Prove hardware readiness now; copy evidence into the report."""
        pin_problem = hardware_encoder_problem(pin)
        if pin_problem is not None:
            return self._not_ready_report(
                pin=pin,
                skips=(),
                eligible=(),
                failures=(Skip("hardware-only pin", pin_problem),),
                problem=pin_problem,
                recording_reason=pin_problem,
                tool_problem=False,
            )

        try:
            inventory = self._discover()
        except Exception as error:  # discovery faults become readable refusals
            inventory = RawInventory(problems=(f"device discovery failed: {error}",))
        plan = plan_candidates(inventory, pin=pin)
        present_adapters = {(adapter.identity, adapter.luid) for adapter in plan.adapters}
        with self._lock:
            for key in list(self._cache):
                if (key[0], key[1]) not in present_adapters:
                    del self._cache[key]
        skips = list(plan.skips)
        for problem in inventory.problems:
            skips.append(Skip("device discovery", problem))

        identity, tool_problem = self._tool_problem()
        if tool_problem:
            return self._not_ready_report(
                pin=pin,
                skips=tuple(skips),
                eligible=plan.candidates,
                failures=(Skip("recording tool", tool_problem),),
                problem=(
                    "the recording tool is not ready (see the line above); nothing "
                    "was changed"
                ),
                recording_reason=tool_problem,
                tool_problem=True,
                tool_identity=identity,
            )

        executable_identity = self._executable_identity(self.tool_path)
        chosen_box = box or clip_normalizer.LANDSCAPE
        targets: List[HardwareTarget] = []
        failures: List[Skip] = []
        pending_busy: List[Tuple[HardwareCandidate, Recipe, ProbeVerdict]] = []
        for candidate in plan.candidates:
            recipe = recipe_for(candidate.encoder, chosen_box)
            verdict = self._probe_target(candidate, recipe, executable_identity)
            subject = (
                f"{candidate.adapter.description} {candidate.encoder.name} "
                f"({candidate.binding.selector})"
            )
            if verdict.target is not None:
                targets.append(verdict.target)
            elif verdict.busy:
                pending_busy.append((candidate, recipe, verdict))
            else:
                failures.append(Skip(subject, verdict.failure))

        # One bounded re-probe after the fixed cooldown, only when no other
        # proved target is already usable.  The allowance is per target for the
        # whole invocation, so a startup re-probe also spends any runtime one.
        if not targets and pending_busy:
            retried: List[Tuple[HardwareCandidate, Recipe, ProbeVerdict]] = []
            fresh = []
            for candidate, recipe, first in pending_busy:
                key = self._cache_key(candidate, recipe, executable_identity)
                with self._lock:
                    if key in self._busy_reprobed:
                        already = True
                    else:
                        already = False
                        self._busy_reprobed.add(key)
                if already:
                    final = ProbeVerdict(
                        target=None,
                        failure=(
                            f"{first.failure} (the one 30-second re-probe for "
                            "this target was already used)"
                        ),
                        busy=False,
                        timed_out=first.timed_out,
                    )
                    with self._lock:
                        self._cache[key] = final
                    retried.append((candidate, recipe, final))
                else:
                    fresh.append((candidate, recipe, first, key))
            if fresh:
                self._cooldown(BUSY_COOLDOWN_SECONDS)
            for candidate, recipe, first, key in fresh:
                adapter_lock = self._adapter_lock(candidate.adapter.identity)
                with adapter_lock:
                    verdict = self._measure(candidate, recipe)
                if verdict.target is not None:
                    with self._lock:
                        self._cache[key] = verdict
                    targets.append(verdict.target)
                else:
                    reason = verdict.failure
                    if verdict.busy:
                        reason = f"{reason} (still busy after one 30-second re-probe)"
                    final = ProbeVerdict(
                        target=None,
                        failure=reason,
                        busy=False,
                        timed_out=verdict.timed_out,
                    )
                    with self._lock:
                        self._cache[key] = final
                    retried.append((candidate, recipe, final))
            pending_busy = retried
        else:
            retried = []
            for candidate, recipe, verdict in pending_busy:
                key = self._cache_key(candidate, recipe, executable_identity)
                final = ProbeVerdict(
                    target=None,
                    failure=(
                        f"{verdict.failure} (another target passed, so no "
                        "30-second re-probe was needed)"
                    ),
                    busy=True,
                )
                with self._lock:
                    self._cache[key] = final
                retried.append((candidate, recipe, final))
            pending_busy = retried

        for candidate, recipe, verdict in pending_busy:
            subject = (
                f"{candidate.adapter.description} {candidate.encoder.name} "
                f"({candidate.binding.selector})"
            )
            failures.append(Skip(subject, verdict.failure))

        if targets:
            return self._ready_report(
                plan,
                tuple(skips),
                tuple(targets),
                tuple(failures),
                identity,
            )
        problem = self._failure_problem(pin, plan, skips, failures, inventory)
        return self._not_ready_report(
            pin=pin,
            skips=tuple(skips),
            eligible=plan.candidates,
            failures=tuple(failures),
            problem=problem,
            recording_reason=problem,
            tool_problem=False,
            tool_identity=identity,
            targets=(),
        )

    @staticmethod
    def _failure_problem(
        pin: Optional[str],
        plan: HardwarePlan,
        skips: Sequence[Skip],
        failures: Sequence[Skip],
        inventory: RawInventory,
    ) -> str:
        details = "; ".join(item.line() for item in failures)
        if not details:
            details = "; ".join(item.line() for item in skips) or "no adapters were reported"
        if pin is not None:
            if not plan.candidates:
                return (
                    f"The exact hardware encoder '{pin}' is unavailable on this "
                    f"machine: no positively identified adapter offers that encoder "
                    f"({details}). No other encoder was used; nothing was changed."
                )
            return (
                f"The exact hardware encoder '{pin}' is unavailable on this "
                f"machine: {details}. No other encoder was used; nothing was changed."
            )
        if not plan.candidates:
            return (
                f"No hardware encoder target is available on this machine: "
                f"{details}. Nothing was changed."
            )
        return (
            f"No hardware encoder target passed the cleanup test: {details}. "
            "Nothing was changed."
        )

    def _ready_report(
        self,
        plan: HardwarePlan,
        skips: Tuple[Skip, ...],
        targets: Tuple[HardwareTarget, ...],
        failures: Tuple[Skip, ...],
        identity: str,
    ) -> HardwareReadiness:
        eligible_pairs = [
            (candidate.adapter, candidate.encoder.name) for candidate in plan.candidates
        ]
        proved_pairs = [
            (target.adapter, target.encoder.name) for target in targets
        ]
        labels = [
            f"{target.encoder.name} on {target.adapter.description} "
            f"({target.backend}, {target.binding.selector})"
            for target in targets
        ]
        recording_reason = (
            f"the recording tool '{self.tool_path}' is ready for hardware-only "
            f"encoding, using {labels[0]}."
        )
        report = self._report_lines(
            eligible_pairs, proved_pairs, skips, failures, ready=True, problem=""
        )
        return HardwareReadiness(
            ready=True,
            targets=targets,
            eligible=plan.candidates,
            skips=skips,
            failures=failures,
            report=report,
            problem="",
            recording_reason=recording_reason,
            recording_ready=True,
            tool_problem=False,
            tool_identity=identity,
        )

    def _not_ready_report(
        self,
        *,
        pin: Optional[str],
        skips: Sequence[Skip],
        eligible: Sequence[HardwareCandidate],
        failures: Sequence[Skip],
        problem: str,
        recording_reason: str,
        tool_problem: bool,
        tool_identity: str = "",
        targets: Sequence[HardwareTarget] = (),
    ) -> HardwareReadiness:
        eligible_pairs = [
            (candidate.adapter, candidate.encoder.name) for candidate in eligible
        ]
        proved_pairs = [(target.adapter, target.encoder.name) for target in targets]
        report = self._report_lines(
            eligible_pairs,
            proved_pairs,
            tuple(skips),
            tuple(failures),
            ready=False,
            problem=problem,
        )
        return HardwareReadiness(
            ready=False,
            targets=tuple(targets),
            eligible=tuple(eligible),
            skips=tuple(skips),
            failures=tuple(failures),
            report=report,
            problem=problem,
            recording_reason=recording_reason,
            recording_ready=False,
            tool_problem=tool_problem,
            tool_identity=tool_identity,
        )

    @staticmethod
    def _report_lines(
        eligible_pairs: Sequence[Tuple[PhysicalAdapter, str]],
        proved_pairs: Sequence[Tuple[PhysicalAdapter, str]],
        skips: Sequence[Skip],
        failures: Sequence[Skip],
        *,
        ready: bool,
        problem: str,
    ) -> Tuple[str, ...]:
        lines = [
            "Mode: hardware-only. Video encoding must use one proved hardware "
            "target; software video encoders are not allowed.",
            "Hardware eligible: "
            + _describe_adapters(_group_encoders(eligible_pairs)),
            "Hardware proved: "
            + _describe_adapters(_group_encoders(proved_pairs)),
            "Hardware excluded: "
            + ("; ".join(skip.line() for skip in skips) if skips else "none"),
        ]
        if failures:
            lines.append(
                "Hardware probe failures: "
                + "; ".join(failure.line() for failure in failures)
            )
        if not ready and problem:
            lines.append(f"Hardware failure: {problem}")
        return tuple(lines)


def default_executable_identity(tool_path: str) -> str:
    """Return a run-local identity that changes when the executable changes."""
    try:
        resolved = os.path.realpath(tool_path if os.path.isabs(tool_path) else shutil.which(tool_path) or tool_path)
        stat = os.stat(resolved)
        return f"{resolved}|{stat.st_size}|{stat.st_mtime_ns}"
    except OSError:
        return f"missing|{tool_path}"


# ---------------------------------------------------------------------------
# Real Windows discovery (DXGI + Display PnP + CUDA)
# ---------------------------------------------------------------------------

def _guid_structure(text: str):
    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_uint32),
            ("Data2", ctypes.c_uint16),
            ("Data3", ctypes.c_uint16),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    raw = uuid.UUID(text).bytes_le
    return GUID(
        int.from_bytes(raw[0:4], "little"),
        int.from_bytes(raw[4:6], "little"),
        int.from_bytes(raw[6:8], "little"),
        (ctypes.c_ubyte * 8)(*raw[8:16]),
    )


def _enumerate_dxgi() -> Tuple[Tuple[DxgiAdapter, ...], Tuple[str, ...]]:
    if os.name != "nt":
        return (), ("DXGI discovery is Windows-only",)
    try:
        from ctypes import wintypes

        class LUID(ctypes.Structure):
            _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]

        class DXGI_ADAPTER_DESC1(ctypes.Structure):
            _fields_ = [
                ("Description", ctypes.c_wchar * 128),
                ("VendorId", wintypes.UINT),
                ("DeviceId", wintypes.UINT),
                ("SubSysId", wintypes.UINT),
                ("Revision", wintypes.UINT),
                ("DedicatedVideoMemory", ctypes.c_size_t),
                ("DedicatedSystemMemory", ctypes.c_size_t),
                ("SharedSystemMemory", ctypes.c_size_t),
                ("AdapterLuid", LUID),
                ("Flags", wintypes.UINT),
            ]

        factory = ctypes.c_void_p()
        iid = _guid_structure("770aae78-f26f-4dba-a829-253c83d1b387")
        hr = ctypes.windll.dxgi.CreateDXGIFactory1(
            ctypes.byref(iid), ctypes.byref(factory)
        )
        if hr < 0:
            return (), (f"DXGI factory creation failed: 0x{hr & 0xffffffff:08x}",)

        def vtable(obj):
            pointer = ctypes.cast(obj, ctypes.POINTER(ctypes.c_void_p)).contents.value
            return ctypes.cast(pointer, ctypes.POINTER(ctypes.c_void_p))

        factory_vt = vtable(factory)
        enum_adapters = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)
        )(factory_vt[12])
        release = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)(factory_vt[2])

        adapters: List[DxgiAdapter] = []
        index = 0
        while True:
            adapter = ctypes.c_void_p()
            hr = enum_adapters(factory, index, ctypes.byref(adapter))
            if hr < 0:
                break
            try:
                adapter_vt = vtable(adapter)
                get_desc1 = ctypes.WINFUNCTYPE(
                    ctypes.c_long,
                    ctypes.c_void_p,
                    ctypes.POINTER(DXGI_ADAPTER_DESC1),
                )(adapter_vt[10])
                desc = DXGI_ADAPTER_DESC1()
                if get_desc1(adapter, ctypes.byref(desc)) >= 0:
                    adapters.append(
                        DxgiAdapter(
                            index=index,
                            luid_low=int(desc.AdapterLuid.LowPart),
                            luid_high=int(desc.AdapterLuid.HighPart),
                            description=str(desc.Description),
                            vendor_id=int(desc.VendorId),
                            device_id=int(desc.DeviceId),
                            software=bool(int(desc.Flags) & SOFTWARE_ADAPTER_FLAG),
                        )
                    )
            finally:
                release(adapter)
            index += 1
        release(factory)
        return tuple(adapters), ()
    except Exception as error:
        return (), (f"DXGI discovery failed: {error}",)


def _enumerate_pnp() -> Tuple[Tuple[PnpAdapter, ...], Tuple[str, ...]]:
    if os.name != "nt":
        return (), ("Windows device discovery is Windows-only",)
    try:
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", ctypes.c_uint32),
                ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        class SP_DEVINFO_DATA(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("ClassGuid", GUID),
                ("DevInst", wintypes.DWORD),
                ("Reserved", ctypes.c_void_p),
            ]

        class DEVPROPKEY(ctypes.Structure):
            _fields_ = [("fmtid", GUID), ("pid", wintypes.ULONG)]

        def make_guid(text):
            raw = uuid.UUID(text).bytes_le
            return GUID(
                int.from_bytes(raw[0:4], "little"),
                int.from_bytes(raw[4:6], "little"),
                int.from_bytes(raw[6:8], "little"),
                (ctypes.c_ubyte * 8)(*raw[8:16]),
            )

        display_class = make_guid("4d36e968-e325-11ce-bfc1-08002be10318")
        luid_fmtid = make_guid("60b193cb-5276-4d0f-96fc-f173abad3ec6")
        location_key = DEVPROPKEY(
            fmtid=make_guid("a45c254e-df1c-4efd-8020-67d146a850e0"), pid=15
        )
        setupapi = ctypes.windll.setupapi
        setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
        setupapi.SetupDiGetClassDevsW.argtypes = [
            ctypes.POINTER(GUID),
            wintypes.LPCWSTR,
            wintypes.HWND,
            wintypes.DWORD,
        ]
        handle = setupapi.SetupDiGetClassDevsW(
            ctypes.byref(display_class), None, None, 2
        )
        if not handle or handle == ctypes.c_void_p(-1).value:
            return (), ("Windows display device discovery failed",)
        results: List[PnpAdapter] = []
        try:
            index = 0
            while True:
                data = SP_DEVINFO_DATA()
                data.cbSize = ctypes.sizeof(SP_DEVINFO_DATA)
                if not setupapi.SetupDiEnumDeviceInfo(
                    ctypes.c_void_p(handle), index, ctypes.byref(data)
                ):
                    break
                index += 1
                instance = ctypes.create_unicode_buffer(1024)
                if not setupapi.SetupDiGetDeviceInstanceIdW(
                    ctypes.c_void_p(handle),
                    ctypes.byref(data),
                    instance,
                    1024,
                    None,
                ):
                    continue
                low_buf = ctypes.create_unicode_buffer(32)
                required = wintypes.DWORD()
                low_ok = setupapi.SetupDiGetDevicePropertyW(
                    ctypes.c_void_p(handle),
                    ctypes.byref(data),
                    ctypes.byref(DEVPROPKEY(fmtid=luid_fmtid, pid=2)),
                    ctypes.byref(wintypes.DWORD()),
                    ctypes.cast(low_buf, ctypes.POINTER(ctypes.c_ubyte)),
                    ctypes.sizeof(low_buf),
                    ctypes.byref(required),
                    0,
                )
                high_buf = ctypes.create_unicode_buffer(32)
                required_high = wintypes.DWORD()
                high_ok = setupapi.SetupDiGetDevicePropertyW(
                    ctypes.c_void_p(handle),
                    ctypes.byref(data),
                    ctypes.byref(DEVPROPKEY(fmtid=luid_fmtid, pid=3)),
                    ctypes.byref(wintypes.DWORD()),
                    ctypes.cast(high_buf, ctypes.POINTER(ctypes.c_ubyte)),
                    ctypes.sizeof(high_buf),
                    ctypes.byref(required_high),
                    0,
                )
                if not low_ok:
                    continue
                luid_low = int(
                    ctypes.cast(low_buf, ctypes.POINTER(ctypes.c_ulonglong)).contents.value
                )
                luid_high = (
                    int(
                        ctypes.cast(
                            high_buf, ctypes.POINTER(ctypes.c_ulong)
                        ).contents.value
                    )
                    if high_ok
                    else 0
                )
                location_buf = ctypes.create_unicode_buffer(512)
                location_required = wintypes.DWORD()
                location_ok = setupapi.SetupDiGetDevicePropertyW(
                    ctypes.c_void_p(handle),
                    ctypes.byref(data),
                    ctypes.byref(location_key),
                    ctypes.byref(wintypes.DWORD()),
                    ctypes.cast(location_buf, ctypes.POINTER(ctypes.c_ubyte)),
                    ctypes.sizeof(location_buf),
                    ctypes.byref(location_required),
                    0,
                )
                results.append(
                    PnpAdapter(
                        instance_id=instance.value,
                        luid_low=luid_low,
                        luid_high=luid_high,
                        location=location_buf.value if location_ok else "",
                    )
                )
        finally:
            setupapi.SetupDiDestroyDeviceInfoList(ctypes.c_void_p(handle))
        return tuple(results), ()
    except Exception as error:
        return (), (f"Windows display device discovery failed: {error}",)


def _enumerate_cuda() -> Tuple[Tuple[CudaDevice, ...], Tuple[str, ...]]:
    if os.name != "nt":
        return (), ()
    try:
        library = ctypes.WinDLL("nvcuda.dll")
    except OSError:
        return (), ()
    try:
        if library.cuInit(0) != 0:
            return (), ("CUDA initialization failed",)
        count = ctypes.c_int()
        if library.cuDeviceGetCount(ctypes.byref(count)) != 0:
            return (), ("CUDA device count failed",)
        devices: List[CudaDevice] = []
        for ordinal in range(count.value):
            device = ctypes.c_int()
            if library.cuDeviceGet(ctypes.byref(device), ordinal) != 0:
                continue
            name = ctypes.create_string_buffer(256)
            if library.cuDeviceGetName(name, 256, device) != 0:
                continue
            luid = (ctypes.c_ubyte * 8)()
            node_mask = ctypes.c_uint()
            getter = getattr(library, "cuDeviceGetLuid", None)
            if getter is None or getter(luid, ctypes.byref(node_mask), device) != 0:
                continue
            raw = bytes(luid)
            low = int.from_bytes(raw[0:4], "little")
            high = int.from_bytes(raw[4:8], "little", signed=True)
            devices.append(
                CudaDevice(
                    ordinal=ordinal,
                    name=name.value.decode("utf-8", "replace"),
                    luid_low=low,
                    luid_high=high,
                    node_mask=int(node_mask.value),
                )
            )
        return tuple(devices), ()
    except Exception as error:
        return (), (f"CUDA discovery failed: {error}",)


def discover_inventory() -> RawInventory:
    """Return the real Windows inventory used by the readiness check."""
    dxgi, dxgi_problems = _enumerate_dxgi()
    pnp, pnp_problems = _enumerate_pnp()
    cuda, cuda_problems = _enumerate_cuda()
    return RawInventory(
        dxgi=dxgi,
        pnp=pnp,
        cuda=cuda,
        problems=dxgi_problems + pnp_problems + cuda_problems,
    )
