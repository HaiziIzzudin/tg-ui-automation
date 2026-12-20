"""Folder admission and lifetime lock seam for the manual Android cleanup.

Ticket 02 supplies the real private-storage adapter. Until then the default
handler fails closed: it admits nothing, creates nothing, and never reports a
folder as safe.
"""

from dataclasses import dataclass
from typing import Optional, Protocol, runtime_checkable

UNAVAILABLE_REASON = (
    "Safe folder admission and its lifetime lock are not available on this "
    "Android build yet. Nothing was changed."
)


@runtime_checkable
class FolderLease(Protocol):
    """The exclusive lifetime lock for one admitted Day Folder."""

    def release(self) -> None:
        """Release the lock after every owned tool has stopped."""


@dataclass(frozen=True)
class AdmissionResult:
    admitted: bool
    reason: str = ""
    folder: str = ""
    lease: Optional[FolderLease] = None


@runtime_checkable
class FolderAdmission(Protocol):
    def admit(self, folder: Optional[str], *, for_run: bool) -> AdmissionResult:
        """Admit one folder for a run or readiness check and hold its lock."""


class UnavailableFolderAdmission:
    def admit(self, folder: Optional[str], *, for_run: bool) -> AdmissionResult:
        return AdmissionResult(
            admitted=False,
            reason=UNAVAILABLE_REASON,
            folder=folder or "",
            lease=None,
        )


def default_folder_admission() -> FolderAdmission:
    return UnavailableFolderAdmission()
