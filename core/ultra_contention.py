"""Typed runtime hardware outcomes and contention recognition.

This module keeps the text/shape recognition for real tool failures and fake
test tools apart from the resource ledger.  The ledger in ``ultra_process``
decides which resource domain a failure affects and applies the freeze, drain,
single counted trial and park rules for this invocation.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from . import hardware_encoding as hw


# A recognized external busy/contended result freezes the affected domain for
# this many stop-aware seconds before its one counted trial.
CONTENTION_COOLDOWN_SECONDS = 10.0

BUSY = "busy"
BINDING_LOST = "binding_lost"
ADAPTER_LOST = "adapter_lost"
CODEC_FAILED = "codec_failed"


@dataclass(frozen=True)
class HardwareFailureInfo:
    """One classified runtime hardware failure."""

    kind: str
    detail: str
    retry_failure_kind: str
    replaceable: bool = True
    contention: bool = False
    parks_domain: bool = False
    scope_hint: str = ""


def _attribute(value: Any, *names: str) -> Any:
    if isinstance(value, dict):
        for name in names:
            if name in value:
                return value[name]
        return None
    for name in names:
        try:
            found = getattr(value, name)
        except Exception:
            continue
        if found is not None:
            return found
    return None


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    if isinstance(value, BaseException):
        parts = []
        for attr in ("output", "diagnostic", "stderr", "message", "reason"):
            found = _attribute(value, attr)
            if found is not None and found is not value:
                parts.append(_text(found))
        parts.append(str(value))
        return " | ".join(part for part in parts if part)
    return str(value)


def outcome_text(outcome: Any) -> str:
    """Extract bounded diagnostic text from common real and fake shapes."""
    if outcome is None:
        return ""
    if isinstance(outcome, (str, bytes, bytearray, BaseException)):
        return _text(outcome)
    parts = []
    for attr in (
        "output",
        "diagnostic",
        "stderr",
        "stdout",
        "message",
        "reason",
        "text",
        "error",
    ):
        found = _attribute(outcome, attr)
        if found is not None and not callable(found):
            parts.append(_text(found))
    if isinstance(outcome, dict):
        for key in ("return_code", "returncode", "status", "exit_code"):
            if key in outcome:
                parts.insert(0, str(outcome[key]))
    return " | ".join(part for part in parts if part)


def _return_code(outcome: Any) -> Optional[int]:
    value = _attribute(
        outcome, "return_code", "returncode", "exit_code", "status"
    )
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _outcome_failed(outcome: Any) -> bool:
    if outcome is None:
        return False
    if isinstance(outcome, BaseException):
        return True
    code = _return_code(outcome)
    feed_complete = _attribute(outcome, "feed_complete")
    if feed_complete is False:
        return True
    if code is not None:
        return code != 0
    if isinstance(outcome, str):
        return bool(outcome.strip())
    text = outcome_text(outcome)
    return bool(text.strip())


def classify_failure_text(text: str) -> Optional[HardwareFailureInfo]:
    """Classify one diagnostic string into a typed runtime outcome."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return None
    lowered = cleaned.casefold()
    scope_hint = ""
    if hw.busy_diagnosis(cleaned):
        return HardwareFailureInfo(
            kind=BUSY,
            detail=cleaned,
            retry_failure_kind="hardware_busy",
            contention=True,
            scope_hint=scope_hint,
        )
    if lowered.startswith("hardware binding refused:"):
        return HardwareFailureInfo(
            kind=BINDING_LOST,
            detail=cleaned,
            retry_failure_kind="binding_lost",
            parks_domain=True,
            scope_hint=scope_hint,
        )
    category = hw.classify_runtime_failure(cleaned)
    if category == "adapter":
        return HardwareFailureInfo(
            kind=ADAPTER_LOST,
            detail=cleaned,
            retry_failure_kind="device_lost",
            parks_domain=True,
            scope_hint=scope_hint,
        )
    if category == "codec":
        return HardwareFailureInfo(
            kind=CODEC_FAILED,
            detail=cleaned,
            retry_failure_kind="codec_failure",
            parks_domain=False,
            scope_hint=scope_hint,
        )
    # A lost/removed binding is a qualifying hardware failure even when a
    # driver phrases it outside the common marker list.
    for marker in (
        "binding lost",
        "binding_lost",
        "lost binding",
        "device lost",
        "device_lost",
        "adapter lost",
        "adapter_lost",
    ):
        if marker in lowered:
            return HardwareFailureInfo(
                kind=BINDING_LOST if "binding" in marker else ADAPTER_LOST,
                detail=cleaned,
                retry_failure_kind="binding_lost"
                if "binding" in marker
                else "device_lost",
                parks_domain=True,
                scope_hint=scope_hint,
            )
    return None


def classify_outcome(outcome: Any) -> Optional[HardwareFailureInfo]:
    """Classify a raw tool outcome or an object carrying hardware failures."""
    if outcome is None:
        return None
    failures = _attribute(outcome, "hardware_failures")
    if failures:
        found = []
        for failure in tuple(failures):
            if isinstance(failure, str):
                text = failure
            else:
                text = _text(_attribute(failure, "output", "diagnostic"))
                if not text:
                    text = _text(failure)
            info = classify_failure_text(text)
            if info is not None:
                found.append(info)
        if not found:
            return None
        rank = {
            ADAPTER_LOST: 0,
            BINDING_LOST: 1,
            CODEC_FAILED: 2,
            BUSY: 3,
        }
        found.sort(key=lambda item: rank.get(item.kind, 9))
        return found[0]
    if not _outcome_failed(outcome):
        return None
    text = outcome_text(outcome)
    info = classify_failure_text(text)
    if info is None:
        return None
    scope = _attribute(
        outcome, "contention_scope", "scope_hint", "resource_scope", "domain"
    )
    if isinstance(scope, str) and scope.strip():
        return HardwareFailureInfo(
            kind=info.kind,
            detail=info.detail,
            retry_failure_kind=info.retry_failure_kind,
            replaceable=info.replaceable,
            contention=info.contention,
            parks_domain=info.parks_domain,
            scope_hint=scope.strip(),
        )
    return info


def classify_staged_failure(
    outcome: Any, fallback_reason: str = ""
) -> Optional[HardwareFailureInfo]:
    """Typed hardware failure from a staging outcome, never a proof fault."""
    info = classify_outcome(outcome)
    if info is not None:
        return info
    # Only the explicit hardware refusal recorded in the outcome's failure
    # list counts.  A proof, join, identity or publication reason must not
    # become a hardware replacement.
    return None
