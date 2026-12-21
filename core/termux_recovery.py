"""Receipt-backed Original disposition and recovery for the Android Termux day.

One small durable receipt is written per person before the finished day file is
published.  It records the staged output identity and proof facts, the intended
final name, the exact eligible Original identities and unique recovery
destinations under ``<staging-root>/.cleanup-recovery/<token>/``.  Only after
publication has been proved, synced and recorded in the day note are Originals
moved, one at a time, without replacement, on the same filesystem.

Reconciliation reads those receipts before an already-complete answer and
before any rebuild.  A matching source with a vacant destination may be retried;
a matching destination with a missing source recovers a missing ``RECYCLED``
mark once.  Both present, neither present, a changed output or an unverifiable
receipt stops disposition without replacing anything.  Receipts and recovered
files are never automatically expired or hard-deleted.
"""

import hashlib
import json
import os
import stat as stat_module
import uuid
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import cleanup_engine
from . import config
from . import termux_storage

RECEIPT_NAME = "receipt.json"
RECEIPT_VERSION = 1
EMPTY_FOLDER_DIR = "empty-folders"
EMPTY_CLIP_SHORT = "empty-clip"


class ReceiptError(ValueError):
    """A recovery receipt is missing, malformed or cannot be trusted."""


@dataclass(frozen=True)
class ReceiptOriginal:
    relative_path: str
    device: int
    inode: int
    size: int
    mtime_ns: int
    recovery_relative: str
    sha256: str = ""

    def to_dict(self) -> dict:
        return {
            "relative_path": self.relative_path,
            "device": self.device,
            "inode": self.inode,
            "size": self.size,
            "mtime_ns": self.mtime_ns,
            "recovery_relative": self.recovery_relative,
            "sha256": self.sha256,
        }


@dataclass(frozen=True)
class Receipt:
    token: str
    day_folder: str
    person: str
    final_relative: str
    temporary_relative: str
    record_kind: str
    record_detail: str
    staged_device: int
    staged_inode: int
    staged_size: int
    staged_mtime_ns: int
    sha256: str
    originals: Tuple[ReceiptOriginal, ...]
    folder_relative: str
    folder_destination: str
    receipt_path: str
    auxiliary_records: Tuple[Tuple[str, str, str], ...] = ()

    @property
    def staged_identity(self) -> Tuple[int, int, int, int]:
        return (
            self.staged_device,
            self.staged_inode,
            self.staged_size,
            self.staged_mtime_ns,
        )


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _identity_tuple(identity) -> Tuple[int, int, int, int]:
    return (
        int(identity.device),
        int(identity.inode),
        int(identity.size),
        int(identity.mtime_ns),
    )


def _same_file_identity(identity, device, inode, size, mtime_ns) -> bool:
    return (
        int(identity.device) == int(device)
        and int(identity.inode) == int(inode)
        and int(identity.size) == int(size)
        and int(identity.mtime_ns) == int(mtime_ns)
    )


def _relative_from_day(day_folder: str, path: str) -> str:
    relative = os.path.relpath(
        os.path.abspath(os.path.normpath(path)),
        os.path.abspath(os.path.normpath(day_folder)),
    ).replace(os.sep, "/")
    return termux_storage.validate_relative_note_path(relative)


def _day_relative_to_staging(staging_root: str, day_folder: str) -> str:
    relative = os.path.relpath(
        os.path.abspath(os.path.normpath(day_folder)),
        os.path.abspath(os.path.normpath(staging_root)),
    ).replace(os.sep, "/")
    return termux_storage.validate_relative_note_path(relative)


def _receipt_file_path(staging_root: str, token: str) -> str:
    return os.path.join(
        termux_storage.recovery_receipt_dir(staging_root, token), RECEIPT_NAME
    )


def _recovery_folder_destination(staging_root: str, token: str, relative: str) -> str:
    normalized = termux_storage.validate_relative_note_path(relative)
    token_dir = termux_storage.recovery_receipt_dir(staging_root, token)
    destination = os.path.normpath(
        os.path.join(token_dir, EMPTY_FOLDER_DIR, *normalized.split("/"))
    )
    if not termux_storage._is_within_norm(destination, token_dir):
        raise termux_storage.UnsafeNotePath(
            "The recovery folder destination escapes its receipt folder."
        )
    return destination


def _write_receipt(
    staging_root: str,
    payload: dict,
    token: str,
    seam: termux_storage.LocalStorageOS,
) -> str:
    recovery_root, _created = termux_storage.ensure_recovery_root(
        staging_root, os_adapter=seam
    )
    token_dir = termux_storage.recovery_receipt_dir(staging_root, token)
    try:
        seam.mkdir(token_dir, 0o700)
    except FileExistsError:
        raise ReceiptError("The unique recovery receipt name was already in use.")
    receipt_path = os.path.join(token_dir, RECEIPT_NAME)
    data = (
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    try:
        fd = seam.open_exclusive(receipt_path, 0o600)
        try:
            seam.write_all(fd, data)
            seam.fsync_fd(fd)
        finally:
            seam.close_fd(fd)
        seam.sync_dir(token_dir)
        seam.sync_dir(recovery_root)
    except BaseException:
        try:
            if seam.path_exists(receipt_path):
                seam.remove_file(receipt_path)
            seam.rmdir(token_dir)
        except OSError:
            pass
        raise
    return receipt_path


def _require_int(value, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ReceiptError(f"The receipt field '{label}' is not a whole number.")
    return value


def _require_text(value, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ReceiptError(f"The receipt field '{label}' is not text.")
    return value


def _require_sha256(value, label: str) -> str:
    digest = _require_text(value, label)
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ReceiptError(f"The receipt field '{label}' is not a content hash.")
    return digest


def parse_receipt(text: str, token_dir_name: str, receipt_path: str) -> Receipt:
    try:
        data = json.loads(text)
    except (ValueError, TypeError) as error:
        raise ReceiptError(f"The recovery receipt is not valid JSON: {error}.") from error
    if not isinstance(data, dict):
        raise ReceiptError("The recovery receipt is not one JSON object.")
    required = {
        "version",
        "token",
        "day_folder",
        "person",
        "final_relative",
        "temporary_relative",
        "record_kind",
        "record_detail",
        "staged_identity",
        "proof",
        "originals",
        "folder_relative",
        "folder_destination",
    }
    missing = sorted(required - set(data))
    if missing:
        raise ReceiptError(
            "The recovery receipt is missing field(s): " + ", ".join(missing) + "."
        )
    if data["version"] != RECEIPT_VERSION:
        raise ReceiptError("The recovery receipt has an unknown version.")
    token = _require_text(data["token"], "token")
    termux_storage._safe_token(token)
    if token != token_dir_name:
        raise ReceiptError("The recovery receipt name does not match its folder.")
    day_folder = termux_storage.validate_relative_note_path(
        _require_text(data["day_folder"], "day_folder")
    )
    person = _require_text(data["person"], "person")
    final_relative = termux_storage.validate_relative_note_path(
        _require_text(data["final_relative"], "final_relative")
    )
    if "/" in final_relative:
        raise ReceiptError("The receipt's final name is not at the top of the day.")
    temporary_relative = termux_storage.validate_relative_note_path(
        _require_text(data["temporary_relative"], "temporary_relative")
    )
    record_kind = _require_text(data["record_kind"], "record_kind")
    if record_kind not in (cleanup_engine.NOTE_FIXED, cleanup_engine.NOTE_MERGED):
        raise ReceiptError("The receipt's done mark kind is not a finished day kind.")
    record_detail = data["record_detail"]
    if not isinstance(record_detail, str):
        raise ReceiptError("The receipt's done mark detail is not text.")
    staged = data["staged_identity"]
    if not isinstance(staged, dict):
        raise ReceiptError("The receipt's staged identity is malformed.")
    staged_device = _require_int(staged.get("device"), "staged_identity.device")
    staged_inode = _require_int(staged.get("inode"), "staged_identity.inode")
    staged_size = _require_int(staged.get("size"), "staged_identity.size")
    staged_mtime = _require_int(staged.get("mtime_ns"), "staged_identity.mtime_ns")
    proof = data["proof"]
    if not isinstance(proof, dict):
        raise ReceiptError("The receipt's proof facts are malformed.")
    if proof.get("record_kind") != record_kind:
        raise ReceiptError("The receipt's proof does not match its done mark kind.")
    if proof.get("verified") is not True:
        raise ReceiptError("The receipt does not record a verified output.")
    sha256 = _require_text(proof.get("sha256"), "proof.sha256")
    if len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
        raise ReceiptError("The receipt's proof hash is malformed.")
    _require_int(proof.get("size"), "proof.size")
    _require_int(proof.get("mtime_ns"), "proof.mtime_ns")
    originals_data = data["originals"]
    if not isinstance(originals_data, list):
        raise ReceiptError("The receipt's Original list is malformed.")
    originals: List[ReceiptOriginal] = []
    seen_paths = set()
    seen_objects = set()
    for index, item in enumerate(originals_data):
        if not isinstance(item, dict):
            raise ReceiptError("One receipt Original entry is malformed.")
        label = f"originals[{index}]"
        relative = termux_storage.validate_relative_note_path(
            _require_text(item.get("relative_path"), label + ".relative_path")
        )
        recovery_relative = termux_storage.validate_relative_note_path(
            _require_text(item.get("recovery_relative"), label + ".recovery_relative")
        )
        if recovery_relative != relative:
            raise ReceiptError(
                "A receipt recovery destination does not preserve the Original's "
                "relative path."
            )
        if relative in seen_paths:
            raise ReceiptError("The receipt names one Original more than once.")
        seen_paths.add(relative)
        device = _require_int(item.get("device"), label + ".device")
        inode = _require_int(item.get("inode"), label + ".inode")
        object_key = (device, inode)
        if object_key in seen_objects:
            raise ReceiptError(
                "The receipt names one physical Original more than once."
            )
        seen_objects.add(object_key)
        if "sha256" in item:
            original_sha256 = _require_sha256(
                item.get("sha256"), label + ".sha256"
            )
        else:
            # Older receipts carried no Original content proof.  They are read
            # so the affected person can be held safely, but no move is ever
            # authorized without the content hash.
            original_sha256 = ""
        originals.append(
            ReceiptOriginal(
                relative_path=relative,
                device=device,
                inode=inode,
                size=_require_int(item.get("size"), label + ".size"),
                mtime_ns=_require_int(item.get("mtime_ns"), label + ".mtime_ns"),
                recovery_relative=recovery_relative,
                sha256=original_sha256,
            )
        )
    folder_relative = termux_storage.validate_relative_note_path(
        _require_text(data["folder_relative"], "folder_relative")
    )
    folder_destination = termux_storage.validate_relative_note_path(
        _require_text(data["folder_destination"], "folder_destination")
    )
    if not folder_destination.startswith(EMPTY_FOLDER_DIR + "/"):
        raise ReceiptError("The receipt's Person Folder destination is malformed.")
    auxiliaries_data = data.get("auxiliary_records", [])
    if not isinstance(auxiliaries_data, list):
        raise ReceiptError("The receipt's auxiliary note records are malformed.")
    auxiliary_records: List[Tuple[str, str, str]] = []
    for index, item in enumerate(auxiliaries_data):
        if not isinstance(item, list) or len(item) != 3:
            raise ReceiptError("One receipt auxiliary note record is malformed.")
        aux_kind, aux_path, aux_detail = item
        if aux_kind not in (cleanup_engine.NOTE_SILENCE, cleanup_engine.NOTE_BLACK):
            raise ReceiptError("A receipt auxiliary note record has an unknown kind.")
        aux_path = termux_storage.validate_relative_note_path(
            _require_text(aux_path, f"auxiliary_records[{index}].path")
        )
        if not isinstance(aux_detail, str):
            raise ReceiptError("A receipt auxiliary note detail is not text.")
        auxiliary_records.append((aux_kind, aux_path, aux_detail))
    return Receipt(
        token=token,
        day_folder=day_folder,
        person=person,
        final_relative=final_relative,
        temporary_relative=temporary_relative,
        record_kind=record_kind,
        record_detail=record_detail,
        staged_device=staged_device,
        staged_inode=staged_inode,
        staged_size=staged_size,
        staged_mtime_ns=staged_mtime,
        sha256=sha256,
        originals=tuple(originals),
        folder_relative=folder_relative,
        folder_destination=folder_destination,
        receipt_path=receipt_path,
        auxiliary_records=tuple(auxiliary_records),
    )


def load_receipt(
    staging_root: str,
    token: str,
    *,
    os_adapter: Optional[termux_storage.LocalStorageOS] = None,
) -> Receipt:
    seam = os_adapter or termux_storage.LocalStorageOS()
    path = _receipt_file_path(staging_root, token)
    token_dir = termux_storage.recovery_receipt_dir(staging_root, token)
    try:
        entries = seam.list_entries(token_dir)
    except OSError:
        entries = []
    names = [entry.name for entry in entries]
    if RECEIPT_NAME not in names:
        folded = [
            name
            for name in names
            if name.casefold() == RECEIPT_NAME.casefold()
            and name != RECEIPT_NAME
        ]
        if folded:
            raise ReceiptError(
                "The recovery receipt file name is stored as "
                + ", ".join(f"'{name}'" for name in folded)
                + " instead of its exact recorded name; a case-only rename is "
                "a discrepancy and the receipt is not used."
            )
    else:
        path = os.path.join(token_dir, RECEIPT_NAME)
    termux_storage.validate_private_record(path, os_adapter=seam)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
    except (OSError, UnicodeError) as error:
        raise ReceiptError(f"The recovery receipt could not be read: {error}.") from error
    return parse_receipt(text, token, path)


def day_receipts(
    staging_root: str,
    day_folder: str,
    *,
    os_adapter: Optional[termux_storage.LocalStorageOS] = None,
) -> Tuple[Receipt, ...]:
    """Load every receipt belonging to *day_folder*, safely and in stable order."""
    seam = os_adapter or termux_storage.LocalStorageOS()
    root = termux_storage.recovery_root_for(
        os.path.abspath(os.path.normpath(staging_root))
    )
    if not seam.path_exists(root):
        return ()
    root_info = seam.lstat(root)
    if stat_module.S_ISLNK(root_info.st_mode) or not stat_module.S_ISDIR(
        root_info.st_mode
    ):
        raise ReceiptError(
            "The reserved recovery folder is a link or not a folder; cleanup "
            "refuses to read receipts through it."
        )
    wanted_day = _day_relative_to_staging(staging_root, day_folder)
    receipts: List[Receipt] = []
    for entry in seam.list_entries(root):
        if entry.kind != "dir":
            continue
        try:
            termux_storage._safe_token(entry.name)
        except termux_storage.StorageError:
            continue
        receipt_path = os.path.join(entry.path, RECEIPT_NAME)
        try:
            token_entries = seam.list_entries(entry.path)
        except OSError:
            token_entries = []
        token_names = [item.name for item in token_entries]
        if RECEIPT_NAME not in token_names:
            folded = [
                name
                for name in token_names
                if name.casefold() == RECEIPT_NAME.casefold()
                and name != RECEIPT_NAME
            ]
            if folded:
                raise ReceiptError(
                    f"The recovery receipt in '{entry.path}' is stored as "
                    + ", ".join(f"'{name}'" for name in folded)
                    + " instead of its exact recorded name; a case-only rename "
                    "is a discrepancy, so no recovery record is used."
                )
            continue
        if not seam.path_exists(receipt_path):
            continue
        receipt = load_receipt(staging_root, entry.name, os_adapter=seam)
        if receipt.day_folder != wanted_day:
            continue
        receipts.append(receipt)
    return tuple(receipts)


def retrieve_original(
    staging_root: str,
    token: str,
    relative_path: str,
    destination_directory: str,
    *,
    os_adapter: Optional[termux_storage.LocalStorageOS] = None,
) -> str:
    """Copy one recovered Original to a separate directory without overwriting.

    The recovery copy stays where it is.  The destination keeps the Original's
    recorded relative path under *destination_directory*, and an existing file
    there is refused rather than replaced.
    """
    seam = os_adapter or termux_storage.LocalStorageOS()
    receipt = load_receipt(staging_root, token, os_adapter=seam)
    normalized = termux_storage.validate_relative_note_path(relative_path)
    entry = next(
        (
            item
            for item in receipt.originals
            if item.relative_path == normalized
        ),
        None,
    )
    if entry is None:
        raise ReceiptError(
            "That Original is not listed in this recovery receipt."
        )
    recovery_relative = (
        f"{termux_storage.RESERVED_RECOVERY_NAME}/{receipt.token}/"
        f"{entry.recovery_relative}"
    )
    lookup = termux_storage.lookup_exact_path(
        staging_root, recovery_relative, os_adapter=seam
    )
    if lookup.status == "folded":
        raise ReceiptError(
            "The recovery copy is stored with a case-different name "
            + ", ".join(f"'{name}'" for name in lookup.candidates)
            + "; a case-only rename is a discrepancy and is not used."
        )
    source = termux_storage.recovery_path_for(
        staging_root, entry.recovery_relative, receipt.token
    )
    if lookup.status == "exact":
        source = lookup.path
    source_info = seam.lstat(source)
    if stat_module.S_ISLNK(source_info.st_mode) or not stat_module.S_ISREG(
        source_info.st_mode
    ):
        raise termux_storage.UnsafePath(
            "The recovery copy is not an ordinary file."
        )
    identity = termux_storage.FileIdentity.from_stat(source_info)
    if not _same_file_identity(
        identity, entry.device, entry.inode, entry.size, entry.mtime_ns
    ):
        raise ReceiptError(
            "The recovery copy no longer matches the identity in its receipt."
        )
    if not entry.sha256 or _sha256_file(source) != entry.sha256:
        raise ReceiptError(
            "The recovery copy no longer matches the content in its receipt."
        )
    recovery_root = os.path.abspath(
        os.path.normpath(termux_storage.recovery_root_for(staging_root))
    )
    dest_dir = os.path.abspath(os.path.normpath(destination_directory))
    if termux_storage._is_within_norm(dest_dir, recovery_root):
        raise termux_storage.UnsafePath(
            "Retrieved Originals must be copied to a separate directory, not "
            "back into the recovery folder."
        )
    dest_info = seam.lstat(dest_dir) if seam.path_exists(dest_dir) else None
    if dest_info is None:
        seam.makedirs(dest_dir, 0o700)
    elif stat_module.S_ISLNK(dest_info.st_mode) or not stat_module.S_ISDIR(
        dest_info.st_mode
    ):
        raise termux_storage.UnsafePath(
            "The retrieval destination is not an ordinary folder."
        )
    target = os.path.normpath(
        os.path.join(dest_dir, *normalized.split("/"))
    )
    if not termux_storage._is_within_norm(target, dest_dir):
        raise termux_storage.UnsafeNotePath(
            "The retrieval destination escapes the chosen folder."
        )
    target_parent = os.path.dirname(target)
    if target_parent != dest_dir:
        seam.makedirs(target_parent, 0o700)
    try:
        fd = seam.open_exclusive(target, 0o600)
    except FileExistsError as error:
        raise FileExistsError(
            f"The retrieval destination '{target}' already exists; nothing was "
            "overwritten."
        ) from error
    try:
        with open(source, "rb") as reader:
            while True:
                chunk = reader.read(1024 * 1024)
                if not chunk:
                    break
                seam.write_all(fd, chunk)
        seam.fsync_fd(fd)
    except BaseException:
        try:
            seam.close_fd(fd)
        except OSError:
            pass
        try:
            seam.remove_file(target)
        except OSError:
            pass
        raise
    seam.close_fd(fd)
    seam.sync_dir(target_parent)
    return target


def _path_key(path: str) -> str:
    return str(path).replace("\\", "/")


def _has_record(note, kind: str, path: str) -> bool:
    if note is None:
        return False
    wanted = _path_key(path)
    return any(
        record.kind == kind and _path_key(record.path) == wanted
        for record in note.all_records()
    )


def _done_mark_kind(note, path: str) -> str:
    if note is None:
        return ""
    wanted = _path_key(path)
    for record in note.all_records():
        if (
            record.kind in (cleanup_engine.NOTE_FIXED, cleanup_engine.NOTE_MERGED)
            and _path_key(record.path) == wanted
        ):
            return record.kind
    return ""


@dataclass(frozen=True)
class ReceiptOutcome:
    failure: str = ""
    messages: Tuple[str, ...] = ()
    changed: bool = False
    moved_any: bool = False
    machine_fault: bool = False
    handled_person: bool = True
    extra_failed: Tuple[Tuple[str, str], ...] = ()


class RecoveryDisposition(cleanup_engine.DayDisposition):
    """Android receipt-backed disposition for both move-to-recovery and keep."""

    readiness_line = (
        "Originals: eligible Originals move to private recovery without "
        "replacement after the finished day file is verified and recorded."
    )

    def __init__(
        self,
        day_folder: str,
        staging_root: str,
        *,
        originals_mode: str = config.ORIGINALS_MOVE,
        leftover_originals: str = cleanup_engine.LEFTOVER_ORIGINALS_FINISH,
        os_adapter: Optional[termux_storage.LocalStorageOS] = None,
    ):
        self.day_folder = os.path.abspath(os.path.normpath(str(day_folder)))
        self.staging_root = os.path.abspath(os.path.normpath(str(staging_root)))
        self.originals_mode = (
            config.ORIGINALS_KEEP if str(originals_mode).strip().lower() == config.ORIGINALS_KEEP
            else config.ORIGINALS_MOVE
        )
        self.leftover_originals = (
            cleanup_engine.LEFTOVER_ORIGINALS_REPORT
            if str(leftover_originals).strip().lower()
            == cleanup_engine.LEFTOVER_ORIGINALS_REPORT
            else cleanup_engine.LEFTOVER_ORIGINALS_FINISH
        )
        self._os = os_adapter or termux_storage.LocalStorageOS()
        self._prepared: Dict[str, Receipt] = {}
        self.messages_seen: List[str] = []

    # -- before publication -------------------------------------------------

    def before_publish(self, context) -> Optional[str]:
        if self.originals_mode == config.ORIGINALS_KEEP:
            return None
        try:
            token = uuid.uuid4().hex[:16]
            day_relative = _day_relative_to_staging(
                self.staging_root, context.day_folder
            )
            final_relative = _relative_from_day(
                context.day_folder, context.final_path
            )
            temporary_relative = _relative_from_day(
                context.day_folder, context.temporary_path
            )
            temp_info = self._os.lstat(context.temporary_path)
            if stat_module.S_ISLNK(temp_info.st_mode) or not stat_module.S_ISREG(
                temp_info.st_mode
            ):
                return (
                    "the finished file is not an ordinary file, so it was not "
                    "published and every Original stays where it lies"
                )
            temp_identity = termux_storage.FileIdentity.from_stat(temp_info)
            digest = _sha256_file(context.temporary_path)
            originals: List[ReceiptOriginal] = []
            seen_paths = set()
            seen_objects = set()
            for original in context.originals:
                relative = _relative_from_day(context.day_folder, original)
                if relative in seen_paths:
                    continue
                seen_paths.add(relative)
                info = self._os.lstat(original)
                if stat_module.S_ISLNK(info.st_mode) or not stat_module.S_ISREG(
                    info.st_mode
                ):
                    return (
                        f"the Original '{relative}' is not an ordinary file, so "
                        "the finished day was not published and nothing was moved"
                    )
                if info.st_nlink > 1:
                    return (
                        f"the Original '{relative}' is hard-linked, so the "
                        "finished day was not published and nothing was moved"
                    )
                object_key = (int(info.st_dev), int(info.st_ino))
                if object_key in seen_objects:
                    return (
                        f"the Original '{relative}' names the same physical file "
                        "as an earlier Original, so the finished day was not "
                        "published and nothing was moved"
                    )
                seen_objects.add(object_key)
                originals.append(
                    ReceiptOriginal(
                        relative_path=relative,
                        device=int(info.st_dev),
                        inode=int(info.st_ino),
                        size=int(info.st_size),
                        mtime_ns=int(info.st_mtime_ns),
                        recovery_relative=relative,
                        sha256=_sha256_file(original),
                    )
                )
            folder_relative = _relative_from_day(
                context.day_folder, context.person_folder
            )
            folder_destination = f"{EMPTY_FOLDER_DIR}/{folder_relative}"
            payload = {
                "version": RECEIPT_VERSION,
                "token": token,
                "day_folder": day_relative,
                "person": context.person,
                "final_relative": final_relative,
                "temporary_relative": temporary_relative,
                "record_kind": context.record_kind,
                "record_detail": context.record_detail,
                "staged_identity": {
                    "device": int(temp_identity.device),
                    "inode": int(temp_identity.inode),
                    "size": int(temp_identity.size),
                    "mtime_ns": int(temp_identity.mtime_ns),
                },
                "proof": {
                    "record_kind": context.record_kind,
                    "record_detail": context.record_detail,
                    "verified": True,
                    "sha256": digest,
                    "size": int(temp_identity.size),
                    "mtime_ns": int(temp_identity.mtime_ns),
                },
                "originals": [item.to_dict() for item in originals],
                "folder_relative": folder_relative,
                "folder_destination": folder_destination,
                "auxiliary_records": [
                    [kind, path, detail]
                    for kind, path, detail in getattr(
                        context, "auxiliary_records", ()
                    )
                ],
            }
            receipt_path = _write_receipt(
                self.staging_root, payload, token, self._os
            )
            receipt = parse_receipt(
                json.dumps(payload), token, receipt_path
            )
            self._prepared[
                os.path.abspath(os.path.normpath(context.final_path))
            ] = receipt
            return None
        except Exception as error:
            return (
                "the recovery record for the finished file could not be written "
                f"before publication ({_one_line(str(error))}), so nothing was "
                "published and every Original stays where it lies"
            )

    # -- after publication --------------------------------------------------

    def after_publish(self, context):
        if self.originals_mode == config.ORIGINALS_KEEP:
            originals = tuple(context.originals)
            message = (
                f"{context.person}: Originals and the Person Folder were kept in "
                "place on purpose because the cleanup is set to keep them."
            )
            self.messages_seen.append(message)
            return cleanup_engine.DispositionOutcome(
                kept_originals=originals,
                kept_folder=context.person_folder,
                messages=(message,),
            )
        key = os.path.abspath(os.path.normpath(context.final_path))
        receipt = self._prepared.pop(key, None)
        if receipt is None:
            return cleanup_engine.DispositionOutcome(
                failure=(
                    f"{context.person}: the recovery record for the finished file "
                    "was missing before any Original could be moved; nothing was "
                    "moved"
                ),
                machine_fault=True,
            )
        guard = context.input_guard

        def before_change(action: str) -> Optional[str]:
            if guard is None:
                return None
            try:
                changes = guard.recheck_commit()
            except Exception as error:
                return (
                    f"The staged folder could not be checked before {action}: "
                    f"{error}. Nothing further was moved."
                )
            if changes:
                return (
                    "The staged folder changed before " + action + ": "
                    + ", ".join(change.path for change in changes)
                    + ". Nothing further was moved or recorded."
                )
            return None

        outcome = self._process_receipt(
            receipt,
            note=context.note,
            file_ops=context.file_ops,
            guard=guard,
            before_change=before_change,
            allow_moves=self._moves_allowed(),
            final_verified=False,
            sources=context.originals,
        )
        if outcome.failure:
            return cleanup_engine.DispositionOutcome(
                failure=outcome.failure,
                machine_fault=outcome.machine_fault,
                messages=outcome.messages,
            )
        messages = tuple(outcome.messages)
        for message in messages:
            self.messages_seen.append(message)
        detail = self._promoted_detail(
            context.person, receipt, outcome, context.final_path
        )
        return cleanup_engine.DispositionOutcome(
            messages=messages,
            promoted_detail=detail,
        )

    def _moves_allowed(self) -> bool:
        return (
            self.originals_mode == config.ORIGINALS_MOVE
            and self.leftover_originals == cleanup_engine.LEFTOVER_ORIGINALS_FINISH
        )

    def _promoted_detail(self, person, receipt, outcome, final_path) -> str:
        name = os.path.basename(final_path)
        token_dir = termux_storage.recovery_receipt_dir(
            self.staging_root, receipt.token
        )
        if outcome.moved_any:
            return (
                f"{person}: the day file '{name}' passed every check and is at "
                "the top of the day folder; eligible Originals were moved to "
                f"private recovery at '{token_dir}'."
            )
        if self.originals_mode == config.ORIGINALS_KEEP:
            return (
                f"{person}: the day file '{name}' passed every check and is at "
                "the top of the day folder; Originals and the Person Folder were "
                "kept in place on purpose."
            )
        return (
            f"{person}: the day file '{name}' passed every check and is at the "
            "top of the day folder; every remaining Original was left in place "
            f"and private recovery is at '{token_dir}'."
        )

    # -- reconciliation -----------------------------------------------------

    def reconcile(self, context):
        try:
            receipts = day_receipts(
                self.staging_root, self.day_folder, os_adapter=self._os
            )
        except Exception as error:
            return cleanup_engine.RecoveryOutcome(
                fatal=(
                    "The private recovery records could not be read safely, so "
                    f"nothing was moved or rebuilt: {_one_line(str(error))}"
                )
            )
        if not receipts:
            return cleanup_engine.RecoveryOutcome()
        failed: List[Tuple[str, str]] = []
        failed_keys = set()
        messages: List[str] = []
        handled: List[str] = []
        handled_keys = set()
        changed = False

        def add_failed(person: str, reason: str) -> None:
            if person not in failed_keys:
                failed_keys.add(person)
                failed.append((person, reason))

        def add_handled(person: str) -> None:
            if person not in handled_keys:
                handled_keys.add(person)
                handled.append(person)

        # Competing claims for one exact path or physical object stop only the
        # affected people.  Distinct case-different paths and objects do not
        # compete with one another.
        claimed_paths: Dict[str, List[str]] = {}
        claimed_objects: Dict[Tuple[int, int], List[str]] = {}
        token_persons: Dict[str, str] = {}

        def claim_path(path: str, token: str) -> None:
            key = _path_key(path)
            holders = claimed_paths.setdefault(key, [])
            if token not in holders:
                holders.append(token)

        def claim_object(device: int, inode: int, token: str) -> None:
            if device == 0 and inode == 0:
                return
            key = (int(device), int(inode))
            holders = claimed_objects.setdefault(key, [])
            if token not in holders:
                holders.append(token)

        for receipt in receipts:
            token = receipt.token
            token_persons[token] = receipt.person
            claim_path(receipt.final_relative, token)
            claim_path(receipt.folder_relative, token)
            claim_object(receipt.staged_device, receipt.staged_inode, token)
            for entry in receipt.originals:
                claim_path(entry.relative_path, token)
                claim_object(entry.device, entry.inode, token)
        conflicting_tokens = set()
        for holders in list(claimed_paths.values()) + list(claimed_objects.values()):
            if len(set(holders)) > 1:
                conflicting_tokens.update(holders)
        ambiguous_persons = {
            token_persons[token] for token in conflicting_tokens
        }
        for receipt in receipts:
            person = receipt.person
            if person in ambiguous_persons:
                add_failed(
                    person,
                    f"{person}: more than one recovery record claims the same "
                    "exact finished file, Original, folder or physical object, so "
                    "nothing was moved or recorded for this person",
                )
                add_handled(person)
                continue
            outcome = self._reconcile_one(receipt, context)
            if outcome.handled_person:
                add_handled(person)
            messages.extend(outcome.messages)
            changed = changed or outcome.changed
            if outcome.failure:
                add_failed(person, outcome.failure)
            for extra_person, extra_reason in outcome.extra_failed:
                add_failed(extra_person, extra_reason)
                add_handled(extra_person)
        return cleanup_engine.RecoveryOutcome(
            failed=tuple(failed),
            messages=tuple(messages),
            changed=changed,
            handled_persons=tuple(handled),
        )

    def _lookup(self, root: str, relative: str):
        return termux_storage.lookup_exact_path(
            root, relative, os_adapter=self._os
        )

    @staticmethod
    def _candidate_persons(candidate: str, kind: str):
        names: List[str] = []
        if kind in ("original", "folder"):
            if "/" in candidate:
                names.append(candidate.split("/", 1)[0])
            elif candidate:
                names.append(candidate)
        else:
            parsed = cleanup_engine.parse_clip_name(os.path.basename(candidate))
            if parsed is not None and parsed.person:
                names.append(parsed.person)
        return tuple(dict.fromkeys(name for name in names if name))

    def _discrepancy_outcome(
        self,
        receipt: Receipt,
        kind: str,
        relative: str,
        lookup,
        context=None,
        *,
        what: str = "",
        layout=None,
    ) -> ReceiptOutcome:
        label = what or kind
        candidates = ", ".join(f"'{name}'" for name in lookup.candidates)
        reason = (
            f"{receipt.person}: the recovery receipt names the {label} "
            f"'{relative}', but that exact name is not present; a case-different "
            f"entry {candidates or '(unknown)'} exists instead. A case-only "
            "external rename is a discrepancy: the recorded path is not "
            "rewritten and nothing was moved, adopted, rolled back or recorded."
        )
        if layout is None:
            layout = getattr(context, "layout", None)
        layout_names = set(
            getattr(layout, "person_names", ()) or ()
        )
        extras: List[Tuple[str, str]] = []
        for candidate in lookup.candidates:
            for extra in self._candidate_persons(candidate, kind):
                if extra == receipt.person:
                    continue
                if layout_names and extra not in layout_names:
                    continue
                if extra in {person for person, _reason in extras}:
                    continue
                extras.append(
                    (
                        extra,
                        f"{extra}: the recovery receipt for '{receipt.person}' "
                        f"names '{relative}', whose case-different match "
                        f"'{candidate}' is an unresolved discrepancy, so this "
                        "person's files were left untouched",
                    )
                )
        return ReceiptOutcome(
            failure=reason,
            machine_fault=True,
            extra_failed=tuple(extras),
        )

    def _reconcile_one(self, receipt: Receipt, context) -> ReceiptOutcome:
        final_lookup = self._lookup(self.day_folder, receipt.final_relative)
        if final_lookup.status == "folded":
            return self._discrepancy_outcome(
                receipt,
                "final",
                receipt.final_relative,
                final_lookup,
                context,
                what="finished file",
            )
        if final_lookup.status == "unreadable":
            return ReceiptOutcome(
                failure=(
                    f"{receipt.person}: the finished file '{receipt.final_relative}' "
                    f"could not be checked ({final_lookup.problem}); no Original "
                    "was moved"
                ),
                machine_fault=True,
            )
        final_path = (
            final_lookup.path
            if final_lookup.status == "exact"
            else os.path.join(self.day_folder, *receipt.final_relative.split("/"))
        )
        source_final_exists = final_lookup.status == "exact"
        if not source_final_exists:
            # A receipt-backed output that was never published can be retired
            # only when its proved staged file is still exactly the recorded one.
            temp_lookup = self._lookup(
                self.day_folder, receipt.temporary_relative
            )
            if temp_lookup.status == "folded":
                return self._discrepancy_outcome(
                    receipt,
                    "original",
                    receipt.temporary_relative,
                    temp_lookup,
                    context,
                    what="unpublished staged file",
                )
            if temp_lookup.status == "unreadable":
                return ReceiptOutcome(
                    failure=(
                        f"{receipt.person}: the unpublished staged result could "
                        f"not be inspected ({temp_lookup.problem}); nothing "
                        "was deleted or rebuilt"
                    ),
                    machine_fault=True,
                )
            if temp_lookup.status == "exact":
                temp_path = temp_lookup.path
                try:
                    info = self._os.lstat(temp_path)
                except OSError as error:
                    return ReceiptOutcome(
                        failure=(
                            f"{receipt.person}: the unpublished staged result could "
                            f"not be inspected ({_one_line(str(error))}); nothing "
                            "was deleted or rebuilt"
                        ),
                        machine_fault=True,
                    )
                identity = termux_storage.FileIdentity.from_stat(info)
                if (
                    stat_module.S_ISREG(info.st_mode)
                    and _same_file_identity(identity, *receipt.staged_identity)
                    and _sha256_file(temp_path) == receipt.sha256
                ):
                    blocked = context.before_change(
                        "cleaning an unpublished staged result"
                    )
                    if blocked:
                        return ReceiptOutcome(
                            failure=f"{receipt.person}: {blocked}",
                            machine_fault=True,
                        )
                    try:
                        self._os.remove_file(temp_path)
                        self._sync_parent(temp_path)
                        self._retire_unpublished_receipt(receipt)
                    except Exception as error:
                        return ReceiptOutcome(
                            failure=(
                                f"{receipt.person}: the unpublished staged result "
                                f"at '{temp_path}' could not be cleaned ({_one_line(str(error))}); "
                                "every Original stays where it lies"
                            ),
                            machine_fault=True,
                        )
                    return ReceiptOutcome(
                        messages=(
                            f"{receipt.person}: the earlier run stopped before "
                            "publication, so its proved temporary file was cleaned "
                            "and every Original stays where it lies.",
                        ),
                        changed=True,
                        handled_person=False,
                    )
                return ReceiptOutcome(
                    failure=(
                        f"{receipt.person}: the staged file recorded before "
                        f"publication is no longer the one that was verified "
                        f"(at '{temp_path}'); nothing was deleted, moved or rebuilt"
                    ),
                    machine_fault=True,
                )
            return ReceiptOutcome(
                failure=(
                    f"{receipt.person}: the recovery record names finished file "
                    f"'{receipt.final_relative}', but it is missing from the top "
                    "of the day folder and no proved staged file remains; nothing "
                    "was replaced, moved or rebuilt"
                ),
                machine_fault=True,
            )
        # The final file exists with its exact recorded name: verify it is still
        # the recorded, proved output.
        try:
            info = self._os.lstat(final_path)
        except OSError as error:
            return ReceiptOutcome(
                failure=(
                    f"{receipt.person}: the finished file '{receipt.final_relative}' "
                    f"could not be read ({_one_line(str(error))}); no Original was "
                    "moved"
                ),
                machine_fault=True,
            )
        identity = termux_storage.FileIdentity.from_stat(info)
        if (
            stat_module.S_ISLNK(info.st_mode)
            or not stat_module.S_ISREG(info.st_mode)
            or not _same_file_identity(identity, *receipt.staged_identity)
            or _sha256_file(final_path) != receipt.sha256
        ):
            return ReceiptOutcome(
                failure=(
                    f"{receipt.person}: the finished file '{receipt.final_relative}' "
                    "is not the verified output recorded in its recovery receipt "
                    "any more; it was not replaced and no Original was moved"
                ),
                machine_fault=True,
            )
        guard = context.input_guard

        def before_change(action: str) -> Optional[str]:
            return context.before_change(action)

        return self._process_receipt(
            receipt,
            note=context.note,
            file_ops=context.file_ops,
            guard=guard,
            before_change=before_change,
            allow_moves=self._moves_allowed(),
            final_verified=True,
            sources=(),
            layout=getattr(context, "layout", None),
        )

    def _retire_unpublished_receipt(self, receipt: Receipt) -> None:
        receipt_dir = termux_storage.recovery_receipt_dir(
            self.staging_root, receipt.token
        )
        if self._os.path_exists(receipt.receipt_path):
            self._os.remove_file(receipt.receipt_path)
        try:
            self._os.rmdir(receipt_dir)
        except OSError:
            pass
        root = termux_storage.recovery_root_for(self.staging_root)
        if self._os.path_exists(root):
            try:
                self._os.sync_dir(root)
            except OSError:
                pass

    # -- shared receipt processing -----------------------------------------

    def _process_receipt(
        self,
        receipt: Receipt,
        *,
        note,
        file_ops,
        guard,
        before_change: Callable[[str], Optional[str]],
        allow_moves: bool,
        final_verified: bool,
        sources: Sequence[str],
        layout=None,
    ) -> ReceiptOutcome:
        person = receipt.person
        messages: List[str] = []
        changed = False
        moved_any = False
        final_lookup = self._lookup(self.day_folder, receipt.final_relative)
        if final_lookup.status == "folded":
            return self._discrepancy_outcome(
                receipt,
                "final",
                receipt.final_relative,
                final_lookup,
                what="finished file",
            )
        if final_lookup.status != "exact":
            return ReceiptOutcome(
                failure=(
                    f"{person}: the finished file '{receipt.final_relative}' is "
                    + (
                        f"unreadable ({final_lookup.problem})"
                        if final_lookup.status == "unreadable"
                        else "missing from the top of the day folder"
                    )
                    + "; no Original was moved"
                ),
                machine_fault=True,
            )
        final_path = final_lookup.path
        try:
            info = self._os.lstat(final_path)
            identity = termux_storage.FileIdentity.from_stat(info)
            if (
                not stat_module.S_ISREG(info.st_mode)
                or not _same_file_identity(identity, *receipt.staged_identity)
                or _sha256_file(final_path) != receipt.sha256
            ):
                return ReceiptOutcome(
                    failure=(
                        f"{person}: the finished file '{receipt.final_relative}' "
                        "changed or is not the verified output recorded in its "
                        "recovery receipt; no Original was moved"
                    ),
                    machine_fault=True,
                )
            if not final_verified:
                if file_ops is not None:
                    file_ops.sync_file(final_path)
                    file_ops.sync_dir(self.day_folder)
                    file_ops.sync_dir(os.path.dirname(final_path))
        except Exception as error:
            return ReceiptOutcome(
                failure=(
                    f"{person}: the finished file '{receipt.final_relative}' could "
                    f"not be checked and synced before moving Originals "
                    f"({_one_line(str(error))}); no Original was moved"
                ),
                machine_fault=True,
            )

        # A missing done mark is restored only after the final path was re-proved.
        try:
            mark_kind = _done_mark_kind(note, receipt.final_relative)
            if not mark_kind:
                blocked = before_change("recording the finished day file")
                if blocked:
                    return ReceiptOutcome(
                        failure=f"{person}: {blocked}",
                        machine_fault=True,
                    )
                note.append(
                    cleanup_engine.NoteRecord(
                        receipt.record_kind,
                        path=receipt.final_relative,
                        detail=receipt.record_detail,
                    )
                )
                changed = True
                messages.append(
                    f"{person}: the verified day file '{receipt.final_relative}' "
                    "was re-proved at its final name and its missing completion "
                    "mark was recorded once."
                )
            elif mark_kind != receipt.record_kind:
                return ReceiptOutcome(
                    failure=(
                        f"{person}: the day note records '{receipt.final_relative}' "
                        f"as {mark_kind}, but its recovery receipt records "
                        f"{receipt.record_kind}; nothing was moved or replaced"
                    ),
                    machine_fault=True,
                )
        except OSError as error:
            return ReceiptOutcome(
                failure=(
                    f"{person}: the missing completion mark for "
                    f"'{receipt.final_relative}' could not be recorded "
                    f"({_one_line(str(error))}); no Original was moved"
                ),
                machine_fault=True,
            )

        try:
            for aux_kind, aux_path, aux_detail in receipt.auxiliary_records:
                record = cleanup_engine.NoteRecord(
                    aux_kind, path=aux_path, detail=aux_detail
                )
                if note is not None and not note.has(record):
                    note.append_once(record)
                    changed = True
        except OSError as error:
            return ReceiptOutcome(
                failure=(
                    f"{person}: the day note's picture or sound record could not "
                    f"be restored ({_one_line(str(error))}); no Original was moved"
                ),
                machine_fault=True,
            )

        token_dir = termux_storage.recovery_receipt_dir(
            self.staging_root, receipt.token
        )

        def original_matches(path: str, entry: ReceiptOriginal):
            info = self._os.lstat(path)
            if stat_module.S_ISLNK(info.st_mode) or not stat_module.S_ISREG(
                info.st_mode
            ):
                return False, "not an ordinary file"
            identity = termux_storage.FileIdentity.from_stat(info)
            if not _same_file_identity(
                identity,
                entry.device,
                entry.inode,
                entry.size,
                entry.mtime_ns,
            ):
                return False, "physical identity"
            if not entry.sha256 or _sha256_file(path) != entry.sha256:
                return False, "content"
            return True, ""

        for entry in receipt.originals:
            relative = entry.relative_path
            source_lookup = self._lookup(self.day_folder, relative)
            if source_lookup.status == "folded":
                discrepancy = self._discrepancy_outcome(
                    receipt,
                    "original",
                    relative,
                    source_lookup,
                    what="Original",
                    layout=layout,
                )
                return ReceiptOutcome(
                    failure=discrepancy.failure,
                    messages=tuple(messages),
                    changed=changed,
                    moved_any=moved_any,
                    machine_fault=True,
                    extra_failed=discrepancy.extra_failed,
                )
            if source_lookup.status == "unreadable":
                return ReceiptOutcome(
                    failure=(
                        f"{person}: the Original '{relative}' could not be "
                        f"checked ({source_lookup.problem}); nothing was moved"
                    ),
                    messages=tuple(messages),
                    machine_fault=True,
                )
            source = (
                source_lookup.path
                if source_lookup.status == "exact"
                else os.path.join(self.day_folder, *relative.split("/"))
            )
            dest_relative = (
                f"{termux_storage.RESERVED_RECOVERY_NAME}/{receipt.token}/"
                f"{entry.recovery_relative}"
            )
            dest_lookup = self._lookup(self.staging_root, dest_relative)
            if dest_lookup.status == "folded":
                discrepancy = self._discrepancy_outcome(
                    receipt,
                    "original",
                    dest_relative,
                    dest_lookup,
                    what="recovery copy",
                )
                return ReceiptOutcome(
                    failure=discrepancy.failure,
                    messages=tuple(messages),
                    machine_fault=True,
                )
            if dest_lookup.status == "unreadable":
                return ReceiptOutcome(
                    failure=(
                        f"{person}: the recovery copy of '{relative}' could not "
                        f"be checked ({dest_lookup.problem}); nothing further was "
                        "moved"
                    ),
                    messages=tuple(messages),
                    machine_fault=True,
                )
            dest = (
                dest_lookup.path
                if dest_lookup.status == "exact"
                else termux_storage.recovery_path_for(
                    self.staging_root, entry.recovery_relative, receipt.token
                )
            )
            note_marked = _has_record(note, cleanup_engine.NOTE_RECYCLED, relative)
            source_exists = source_lookup.status == "exact"
            dest_exists = dest_lookup.status == "exact"
            if note_marked:
                if source_exists or not dest_exists:
                    return ReceiptOutcome(
                        failure=self._uncertain_message(
                            person, relative, source, dest, "recorded as recycled"
                        ),
                        machine_fault=True,
                    )
                try:
                    matched, mismatch = original_matches(dest, entry)
                except OSError as error:
                    return ReceiptOutcome(
                        failure=(
                            f"{person}: the recovery copy of '{relative}' could not "
                            f"be read ({_one_line(str(error))}); nothing further "
                            "was moved"
                        ),
                        machine_fault=True,
                    )
                if not matched:
                    return ReceiptOutcome(
                        failure=self._uncertain_message(
                            person,
                            relative,
                            source,
                            dest,
                            "identity or content mismatch",
                        ),
                        machine_fault=True,
                    )
                continue
            if source_exists and dest_exists:
                return ReceiptOutcome(
                    failure=self._uncertain_message(
                        person, relative, source, dest, "both are present"
                    ),
                    machine_fault=True,
                )
            if not source_exists and not dest_exists:
                return ReceiptOutcome(
                    failure=self._uncertain_message(
                        person, relative, source, dest, "both are missing"
                    ),
                    machine_fault=True,
                )
            if source_exists and not dest_exists:
                try:
                    matched, mismatch = original_matches(source, entry)
                except Exception as error:
                    return ReceiptOutcome(
                        failure=(
                            f"{person}: the Original '{relative}' could not be "
                            f"checked ({_one_line(str(error))}); nothing was moved"
                        ),
                        machine_fault=True,
                    )
                if not matched:
                    return ReceiptOutcome(
                        failure=(
                            f"{person}: the Original '{relative}' is no longer the "
                            "same physical file recorded before publication"
                            f" ({mismatch}); it was not moved and nothing was "
                            "replaced"
                        ),
                        messages=tuple(messages),
                        machine_fault=True,
                    )
                if not allow_moves:
                    continue
                blocked = before_change(f"moving the Original '{relative}'")
                if blocked:
                    return ReceiptOutcome(
                        failure=f"{person}: {blocked}",
                        machine_fault=True,
                    )
                try:
                    self._make_recovery_parents(staging_root=self.staging_root, token=receipt.token, dest=dest)
                    blocked = before_change(f"moving the Original '{relative}'")
                    if blocked:
                        return ReceiptOutcome(
                            failure=f"{person}: {blocked}",
                            machine_fault=True,
                        )
                    recheck_dest = self._lookup(
                        self.staging_root, dest_relative
                    )
                    if recheck_dest.status == "folded":
                        discrepancy = self._discrepancy_outcome(
                            receipt,
                            "original",
                            dest_relative,
                            recheck_dest,
                            what="recovery copy",
                        )
                        return ReceiptOutcome(
                            failure=discrepancy.failure,
                            messages=tuple(messages),
                            machine_fault=True,
                        )
                    if recheck_dest.status == "exact":
                        return ReceiptOutcome(
                            failure=self._uncertain_message(
                                person, relative, source, dest, "both are present"
                            ),
                            messages=tuple(messages),
                            machine_fault=True,
                        )
                    self._os.rename_noreplace(source, dest)
                except Exception as error:
                    return ReceiptOutcome(
                        failure=self._failure_location_message(
                            person,
                            relative,
                            f"could not be moved to private recovery "
                            f"({_one_line(str(error))})",
                            token_dir,
                            os.path.dirname(source),
                            dest if self._os.path_exists(dest) else "",
                        ),
                        messages=tuple(messages),
                        machine_fault=True,
                    )
                try:
                    moved_info = self._os.lstat(dest)
                    moved_identity = termux_storage.FileIdentity.from_stat(
                        moved_info
                    )
                    if (
                        self._lookup(self.day_folder, relative).status
                        in ("exact", "unreadable")
                        or not stat_module.S_ISREG(moved_info.st_mode)
                        or not _same_file_identity(
                            moved_identity,
                            entry.device,
                            entry.inode,
                            entry.size,
                            entry.mtime_ns,
                        )
                        or _sha256_file(dest) != entry.sha256
                    ):
                        raise ReceiptError(
                            "the moved file did not keep the recorded identity "
                            "and content"
                        )
                    self._sync_parent(source)
                    self._sync_parent(dest)
                except Exception as error:
                    return ReceiptOutcome(
                        failure=self._failure_location_message(
                            person,
                            relative,
                            f"moved but could not be confirmed and synced "
                            f"({_one_line(str(error))})",
                            token_dir,
                            os.path.dirname(source),
                            dest,
                        ),
                        messages=tuple(messages),
                        machine_fault=True,
                    )
                if guard is not None:
                    try:
                        guard.commit_move(source, dest)
                    except Exception:
                        pass
                try:
                    if not _has_record(note, cleanup_engine.NOTE_RECYCLED, relative):
                        note.append(
                            cleanup_engine.NoteRecord(
                                cleanup_engine.NOTE_RECYCLED, path=relative
                            )
                        )
                except Exception as error:
                    return ReceiptOutcome(
                        failure=self._failure_location_message(
                            person,
                            relative,
                            f"moved to private recovery but its note mark could "
                            f"not be recorded ({_one_line(str(error))})",
                            token_dir,
                            os.path.dirname(source),
                            dest,
                        ),
                        messages=tuple(messages),
                        machine_fault=True,
                    )
                changed = True
                moved_any = True
                message = (
                    f"{person}: '{relative}' moved to private recovery at '{dest}'."
                )
                messages.append(message)
                continue
            # Destination present, source absent: recover the missing mark once.
            try:
                matched, mismatch = original_matches(dest, entry)
                if not matched:
                    return ReceiptOutcome(
                        failure=(
                            f"{person}: the recovery copy of '{relative}' at "
                            f"'{dest}' does not match the Original recorded in "
                            f"its receipt ({mismatch}); no mark was recorded and "
                            "nothing was replaced"
                        ),
                        messages=tuple(messages),
                        machine_fault=True,
                    )
                blocked = before_change(
                    f"recording the missing recovery mark for '{relative}'"
                )
                if blocked:
                    return ReceiptOutcome(
                        failure=f"{person}: {blocked}",
                        messages=tuple(messages),
                        machine_fault=True,
                    )
                self._sync_parent(dest)
                source_parent = os.path.dirname(source)
                if self._os.path_exists(source_parent):
                    self._sync_parent(source)
                if not _has_record(note, cleanup_engine.NOTE_RECYCLED, relative):
                    note.append(
                        cleanup_engine.NoteRecord(
                            cleanup_engine.NOTE_RECYCLED, path=relative
                        )
                    )
            except Exception as error:
                return ReceiptOutcome(
                    failure=(
                        f"{person}: the Original '{relative}' is in private "
                        f"recovery at '{dest}', but its missing note mark could "
                        f"not be recorded ({_one_line(str(error))}); the recovery "
                        "copy stays where it is"
                    ),
                    machine_fault=True,
                )
            if guard is not None:
                try:
                    guard.commit_move(source, dest)
                except Exception:
                    pass
            changed = True
            messages.append(
                f"{person}: the recovery copy of '{relative}' at '{dest}' matches "
                "its receipt, so its missing RECYCLED note mark was recorded once."
            )

        # Person Folder: only when truly empty after all planned moves.
        folder_lookup = self._lookup(self.day_folder, receipt.folder_relative)
        if folder_lookup.status == "folded":
            discrepancy = self._discrepancy_outcome(
                receipt,
                "folder",
                receipt.folder_relative,
                folder_lookup,
                what="Person Folder",
            )
            return ReceiptOutcome(
                failure=discrepancy.failure,
                messages=tuple(messages),
                moved_any=moved_any,
                changed=changed,
                machine_fault=True,
            )
        if folder_lookup.status == "unreadable":
            return ReceiptOutcome(
                failure=(
                    f"{person}: the Person Folder '{receipt.folder_relative}' "
                    f"could not be checked ({folder_lookup.problem}); everything "
                    "else that was moved stays in private recovery"
                ),
                messages=tuple(messages),
                moved_any=moved_any,
                changed=changed,
                machine_fault=True,
            )
        folder_source = (
            folder_lookup.path
            if folder_lookup.status == "exact"
            else os.path.join(
                self.day_folder, *receipt.folder_relative.split("/")
            )
        )
        folder_dest_relative = (
            f"{termux_storage.RESERVED_RECOVERY_NAME}/{receipt.token}/"
            f"{EMPTY_FOLDER_DIR}/{receipt.folder_relative}"
        )
        folder_dest_lookup = self._lookup(
            self.staging_root, folder_dest_relative
        )
        if folder_dest_lookup.status == "folded":
            discrepancy = self._discrepancy_outcome(
                receipt,
                "folder",
                folder_dest_relative,
                folder_dest_lookup,
                what="recovery folder",
            )
            return ReceiptOutcome(
                failure=discrepancy.failure,
                messages=tuple(messages),
                moved_any=moved_any,
                changed=changed,
                machine_fault=True,
            )
        if folder_dest_lookup.status == "unreadable":
            return ReceiptOutcome(
                failure=(
                    f"{person}: the recovery folder for the Person Folder could "
                    f"not be checked ({folder_dest_lookup.problem}); everything "
                    "else that was moved stays in private recovery"
                ),
                messages=tuple(messages),
                moved_any=moved_any,
                changed=changed,
                machine_fault=True,
            )
        folder_dest = (
            folder_dest_lookup.path
            if folder_dest_lookup.status == "exact"
            else _recovery_folder_destination(
                self.staging_root, receipt.token, receipt.folder_relative
            )
        )
        folder_src_exists = folder_lookup.status == "exact"
        folder_dest_exists = folder_dest_lookup.status == "exact"
        if folder_src_exists:
            try:
                src_info = self._os.lstat(folder_source)
                if stat_module.S_ISLNK(src_info.st_mode) or not stat_module.S_ISDIR(
                    src_info.st_mode
                ):
                    raise ReceiptError("the Person Folder is not a real folder")
                entries = self._os.list_entries(folder_source)
            except Exception as error:
                return ReceiptOutcome(
                    failure=(
                        f"{person}: the Person Folder could not be checked for "
                        f"emptiness ({_one_line(str(error))}); everything else "
                        "that was moved stays in private recovery"
                    ),
                    messages=tuple(messages),
                    machine_fault=True,
                )
            if folder_dest_exists:
                return ReceiptOutcome(
                    failure=(
                        f"{person}: both the Person Folder '{folder_source}' and "
                        f"its recovery folder '{folder_dest}' are present; nothing "
                        "was moved or replaced"
                    ),
                    messages=tuple(messages),
                    machine_fault=True,
                )
            if not entries and allow_moves:
                blocked = before_change(f"moving the empty Person Folder '{receipt.folder_relative}'")
                if blocked:
                    return ReceiptOutcome(
                        failure=f"{person}: {blocked}",
                        messages=tuple(messages),
                        machine_fault=True,
                    )
                try:
                    self._make_recovery_parents(
                        staging_root=self.staging_root,
                        token=receipt.token,
                        dest=folder_dest,
                    )
                    recheck_folder_dest = self._lookup(
                        self.staging_root, folder_dest_relative
                    )
                    if recheck_folder_dest.status == "folded":
                        raise ReceiptError(
                            "the recovery folder destination differs only in case "
                            "from an existing entry"
                        )
                    if recheck_folder_dest.status == "exact":
                        raise ReceiptError("the recovery folder destination exists")
                    self._os.rename_noreplace(folder_source, folder_dest)
                    if self._lookup(
                        self.day_folder, receipt.folder_relative
                    ).status in ("exact", "unreadable"):
                        raise ReceiptError("the Person Folder still exists after move")
                    dest_info = self._os.lstat(folder_dest)
                    if not stat_module.S_ISDIR(dest_info.st_mode):
                        raise ReceiptError("the moved destination is not a folder")
                    self._os.sync_dir(self.day_folder)
                    self._sync_parent(folder_dest)
                except Exception as error:
                    return ReceiptOutcome(
                        failure=(
                            f"{person}: the empty Person Folder could not be moved "
                            f"to private recovery ({_one_line(str(error))}); "
                            f"moved Originals are in '{token_dir}' and the empty "
                            f"Person Folder is still at '{folder_source}'"
                        ),
                        messages=tuple(messages),
                        machine_fault=True,
                    )
                if guard is not None:
                    try:
                        guard.commit_move(folder_source, folder_dest)
                    except Exception:
                        pass
                changed = True
                moved_any = True
                messages.append(
                    f"{person}: the empty Person Folder moved to private recovery "
                    f"at '{folder_dest}'."
                )
            elif entries:
                messages.append(
                    f"{person}: the Person Folder still holds other contents, so "
                    "it was left in place."
                )
        return ReceiptOutcome(
            messages=tuple(messages), changed=changed, moved_any=moved_any
        )

    # -- small filesystem helpers ------------------------------------------

    def _sync_parent(self, path: str) -> None:
        parent = os.path.dirname(os.path.abspath(os.path.normpath(path)))
        if self._os.path_exists(parent):
            self._os.sync_dir(parent)

    def _make_recovery_parents(
        self, *, staging_root: str, token: str, dest: str
    ) -> None:
        token_dir = termux_storage.recovery_receipt_dir(staging_root, token)
        parent = os.path.dirname(os.path.abspath(os.path.normpath(dest)))
        relative = os.path.relpath(parent, token_dir)
        if relative == os.curdir:
            return
        if relative == os.pardir or relative.startswith(os.pardir + os.sep):
            raise termux_storage.UnsafeNotePath(
                "A recovery destination escapes its receipt folder."
            )
        current = token_dir
        for part in relative.split(os.sep):
            entries = self._os.list_entries(current)
            exact = [entry for entry in entries if entry.name == part]
            if exact:
                info = exact[0]
                if info.kind == "symlink" or info.kind != "dir":
                    raise termux_storage.UnsafePath(
                        f"The recovery folder '{info.path}' is not a real folder."
                    )
                current = info.path
                continue
            folded = [
                entry
                for entry in entries
                if entry.name.casefold() == part.casefold()
            ]
            if folded:
                raise termux_storage.UnsafePath(
                    f"The recovery folder needs '{part}', but only "
                    + ", ".join(f"'{entry.name}'" for entry in folded)
                    + " differs only in case. A case-only external rename is a "
                    "discrepancy; nothing was written there."
                )
            next_path = os.path.join(current, part)
            self._os.mkdir(next_path, 0o700)
            self._os.sync_dir(current)
            current = next_path

    def _uncertain_message(
        self, person: str, relative: str, source: str, dest: str, state: str
    ) -> str:
        return (
            f"{person}: the Original '{relative}' and its recovery copy '{dest}' "
            f"cannot be reconciled ({state}); the Original location is "
            f"'{source}', the recovery copy is at '{dest}', and nothing was "
            "moved or replaced"
        )

    def _failure_location_message(
        self,
        person: str,
        relative: str,
        what: str,
        token_dir: str,
        original_folder: str,
        actual_dest: str,
    ) -> str:
        where = (
            f"it is in private recovery at '{actual_dest}'"
            if actual_dest
            else f"its original folder is '{original_folder}'"
        )
        return (
            f"{person}: the Original '{relative}' {what}; {where}. Private "
            f"recovery is '{token_dir}'; remaining Originals stay where they "
            "are, and rerunning the same command can finish the remaining moves."
        )
