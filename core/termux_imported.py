"""Private recovery moves for imported leftovers and stray Day Files.

Ticket 06 owns receipt-backed Original disposition.  This module owns the two
smaller moves that an imported or interrupted day can require without a receipt:
parking an untracked Day File before an explicit rebuild, and moving an emptied
Person Folder after an older in-folder Day File was relocated.  Both moves use
the reserved private recovery root, a unique token directory, no replacement,
and the same-filesystem no-overwrite primitive in the storage adapter.
"""

import os
import stat as stat_module
import uuid
from typing import Optional

from . import termux_storage
from .file_safety import folded_name_candidates

EMPTY_FOLDER_DIR = "empty-folders"


class ImportedRecoveryError(OSError):
    """A private recovery move failed, possibly after the file already moved."""

    def __init__(self, message: str, destination: str = "") -> None:
        super().__init__(message)
        self.destination = destination


def _relative_folder(path: str, parent: str) -> str:
    relative = os.path.relpath(
        os.path.abspath(os.path.normpath(path)),
        os.path.abspath(os.path.normpath(parent)),
    )
    if relative == os.curdir:
        return ""
    if relative == os.pardir or relative.startswith(os.pardir + os.sep):
        raise termux_storage.UnsafeNotePath(
            "A recovery destination escapes its receipt folder."
        )
    return relative


def _make_parents(seam, root: str, destination: str) -> None:
    parent = os.path.dirname(os.path.abspath(os.path.normpath(destination)))
    relative = _relative_folder(parent, root)
    current = root
    for part in ([] if not relative else relative.split(os.sep)):
        entries = seam.list_entries(current)
        exact = [entry for entry in entries if entry.name == part]
        if exact:
            info = exact[0]
            if info.kind == "symlink" or info.kind != "dir":
                raise termux_storage.UnsafePath(
                    f"The recovery folder '{info.path}' is not a real folder."
                )
            current = info.path
            continue
        folded_names = set(
            folded_name_candidates((entry.name for entry in entries), part)
        )
        folded = [entry for entry in entries if entry.name in folded_names]
        if folded:
            raise termux_storage.UnsafePath(
                f"The recovery folder needs '{part}', but only "
                + ", ".join(f"'{entry.name}'" for entry in folded)
                + " differs only in case. A case-only external rename is a "
                "discrepancy; nothing was written there."
            )
        next_path = os.path.join(current, part)
        seam.mkdir(next_path, 0o700)
        seam.sync_dir(current)
        current = next_path


def _new_token_dir(seam, staging_root: str):
    recovery_root, _created = termux_storage.ensure_recovery_root(
        staging_root, os_adapter=seam
    )
    for _attempt in range(8):
        token = uuid.uuid4().hex[:16]
        token_dir = termux_storage.recovery_receipt_dir(staging_root, token)
        try:
            seam.mkdir(token_dir, 0o700)
        except FileExistsError:
            continue
        seam.sync_dir(recovery_root)
        return token, token_dir
    raise termux_storage.StorageError(
        "A unique private recovery folder name could not be made."
    )


def move_file_to_private_recovery(
    staging_root: str,
    source: str,
    relative: str,
    *,
    os_adapter: Optional[termux_storage.LocalStorageOS] = None,
) -> str:
    """Move one untracked file to private recovery without replacement."""
    seam = os_adapter or termux_storage.LocalStorageOS()
    normalized = termux_storage.validate_relative_note_path(relative)
    if "/" in normalized:
        raise termux_storage.UnsafeNotePath(
            "A stray Day File lives at the top of the Day Folder."
        )
    try:
        info = seam.lstat(source)
    except OSError as error:
        raise ImportedRecoveryError(f"the file could not be read ({error})") from error
    if stat_module.S_ISLNK(info.st_mode) or not stat_module.S_ISREG(info.st_mode):
        raise ImportedRecoveryError("the file is not an ordinary file")
    if info.st_nlink > 1:
        raise ImportedRecoveryError("the file is hard-linked")
    identity = termux_storage.FileIdentity.from_stat(info)
    token, token_dir = _new_token_dir(seam, staging_root)
    destination = termux_storage.recovery_path_for(staging_root, normalized, token)
    try:
        _make_parents(seam, token_dir, destination)
        if seam.path_exists(destination):
            raise FileExistsError(destination)
        seam.rename_noreplace(source, destination)
    except Exception as error:
        if seam.path_exists(destination):
            raise ImportedRecoveryError(
                f"the move could not be confirmed ({error})", destination
            ) from error
        raise ImportedRecoveryError(
            f"it could not be moved to private recovery ({error})"
        ) from error
    try:
        if seam.path_exists(source):
            raise ImportedRecoveryError(
                "the file is still at its old name after the move", destination
            )
        moved = seam.lstat(destination)
        moved_identity = termux_storage.FileIdentity.from_stat(moved)
        if (
            stat_module.S_ISLNK(moved.st_mode)
            or not stat_module.S_ISREG(moved.st_mode)
            or moved_identity.device != identity.device
            or moved_identity.inode != identity.inode
            or moved_identity.size != identity.size
        ):
            raise ImportedRecoveryError(
                "the moved file did not keep its identity", destination
            )
        seam.sync_dir(os.path.dirname(os.path.abspath(source)))
        seam.sync_dir(os.path.dirname(os.path.abspath(destination)))
    except Exception as error:
        message = (
            str(error)
            if isinstance(error, ImportedRecoveryError)
            and str(error).startswith("the ")
            else f"it moved to private recovery but could not be confirmed ({error})"
        )
        raise ImportedRecoveryError(message, destination) from error
    return destination


def move_empty_folder_to_private_recovery(
    staging_root: str,
    source: str,
    relative: str,
    *,
    os_adapter: Optional[termux_storage.LocalStorageOS] = None,
) -> str:
    """Move one truly empty Person Folder to private recovery without replacement."""
    seam = os_adapter or termux_storage.LocalStorageOS()
    normalized = termux_storage.validate_relative_note_path(relative)
    try:
        info = seam.lstat(source)
    except OSError as error:
        raise ImportedRecoveryError(f"the folder could not be read ({error})") from error
    if stat_module.S_ISLNK(info.st_mode) or not stat_module.S_ISDIR(info.st_mode):
        raise ImportedRecoveryError("the Person Folder is not a real folder")
    try:
        entries = seam.list_entries(source)
    except OSError as error:
        raise ImportedRecoveryError(
            f"the folder contents could not be read ({error})"
        ) from error
    if entries:
        raise ImportedRecoveryError("the Person Folder is not empty")
    token, token_dir = _new_token_dir(seam, staging_root)
    destination = os.path.normpath(
        os.path.join(token_dir, EMPTY_FOLDER_DIR, *normalized.split("/"))
    )
    if not termux_storage._is_within_norm(destination, token_dir):
        raise termux_storage.UnsafeNotePath(
            "The recovery folder destination escapes its receipt folder."
        )
    try:
        _make_parents(seam, token_dir, destination)
        if seam.path_exists(destination):
            raise FileExistsError(destination)
        seam.rename_noreplace(source, destination)
    except Exception as error:
        if seam.path_exists(destination):
            raise ImportedRecoveryError(
                f"the folder move could not be confirmed ({error})", destination
            ) from error
        raise ImportedRecoveryError(
            f"the empty Person Folder could not be moved to private recovery ({error})"
        ) from error
    try:
        if seam.path_exists(source):
            raise ImportedRecoveryError(
                "the Person Folder is still at its old name after the move",
                destination,
            )
        moved = seam.lstat(destination)
        if stat_module.S_ISLNK(moved.st_mode) or not stat_module.S_ISDIR(
            moved.st_mode
        ):
            raise ImportedRecoveryError(
                "the moved Person Folder is not a real folder", destination
            )
        seam.sync_dir(os.path.dirname(os.path.abspath(source)))
        seam.sync_dir(os.path.dirname(os.path.abspath(destination)))
    except Exception as error:
        message = (
            str(error)
            if isinstance(error, ImportedRecoveryError)
            and str(error).startswith("the ")
            else f"the folder moved to private recovery but could not be confirmed ({error})"
        )
        raise ImportedRecoveryError(message, destination) from error
    return destination
