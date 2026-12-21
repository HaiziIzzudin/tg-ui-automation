"""Durable ownership claims for List Recorder Person Folders and Clip names.

A Listed Person's Person Folder is recyclable, so the proof that a folder
belongs to one exact username cannot live inside that folder. This module owns
the hidden bookkeeping folder inside the Clips folder. It records, per
Recording Day:

* one durable claim per exact username, linking the username, the written
  Clean Name, the Recording Day, and the physical identity (device and file
  number) of the Person Folder; and
* one reservation per exact first-Clip filename, so two writers or a restart
  within the same second cannot overwrite footage.

The module is deliberately small and plain: claims are JSON files, every
change happens under a cross-process per-day lock, and every failure returns a
plain-English reason instead of raising. Recording faults never stop unrelated
people, and a missing or broken record is always treated as "hold", never as
permission to adopt a folder.
"""

import datetime
import hashlib
import json
import os
import stat
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import List, Optional, Set, Tuple

from . import day_folders

# The recorder-owned bookkeeping folder inside the Clips folder. It sits beside
# the Day Folders, never inside a Person Folder or a Day Folder, so cleanup can
# recycle a finished Person Folder without touching it and no claim is ever
# mistaken for recorded footage.
CLAIMS_FOLDER_NAME = ".list_recorder_claims"

CLAIM_FORMAT_VERSION = 1

LOOKUP_VALID = "valid"
LOOKUP_MISSING = "missing"
LOOKUP_INCOMPLETE = "incomplete"

# How long one claim operation waits for another writer before reporting the
# bookkeeping as busy. Recording retries later; no fault escapes.
LOCK_WAIT_SECONDS = 5.0
LOCK_POLL_SECONDS = 0.02

_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

_THREAD_LOCKS = {}
_THREAD_LOCKS_GUARD = threading.Lock()


@dataclass(frozen=True)
class RecordingClaim:
    """One durable link between a person, a written name, a day and a folder."""

    username: str
    clean_name: str
    recording_day: datetime.date
    folder_path: str
    folder_device: int
    folder_inode: int


@dataclass(frozen=True)
class ClaimLookup:
    """The answer when asking whether an exact username has a claim for a day."""

    status: str
    claim: Optional[RecordingClaim] = None
    reason: str = ""


@dataclass(frozen=True)
class ClaimResult:
    """The answer to preparing a claim or reserving a Clip filename."""

    ok: bool
    claim: Optional[RecordingClaim] = None
    reason: str = ""


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _is_reparse(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    attributes = getattr(st, "st_file_attributes", 0)
    return bool(attributes & _FILE_ATTRIBUTE_REPARSE_POINT)


def _ensure_directory(path: str) -> None:
    """Create *path* and any missing parent, without relying on makedirs.

    Keeping this own small loop means a test or caller that replaces one
    higher-level helper still sees the exact folder error from the folder it
    actually tried to create.
    """
    absolute = os.path.abspath(path)
    if os.path.isdir(absolute):
        return
    if os.path.exists(absolute):
        raise OSError("not a folder")
    parent = os.path.dirname(absolute)
    if parent and parent != absolute:
        _ensure_directory(parent)
    try:
        os.mkdir(absolute)
    except FileExistsError:
        if not os.path.isdir(absolute):
            raise


def _parent_names(folder: str) -> Optional[List[str]]:
    try:
        with os.scandir(folder) as entries:
            return [entry.name for entry in entries]
    except FileNotFoundError:
        return None
    except NotADirectoryError:
        return []
    except OSError:
        return None


@dataclass(frozen=True)
class _FolderState:
    kind: str  # missing, directory, wrong_spelling, unsafe, not_directory
    device: int = 0
    inode: int = 0
    actual_name: str = ""
    reason: str = ""


def _inspect_person_folder(folder_path: str, expected_name: str) -> _FolderState:
    """Look at the actual parent to see what occupies the planned folder slot."""
    absolute = os.path.abspath(folder_path)
    parent = os.path.dirname(absolute)
    names = _parent_names(parent)
    if names is None:
        return _FolderState("missing")
    if expected_name in names:
        try:
            st = os.lstat(absolute)
        except OSError as exc:
            return _FolderState(
                "unsafe", reason=f"The Person Folder '{absolute}' could not be read: {exc}"
            )
        if _is_reparse(st):
            return _FolderState(
                "unsafe",
                reason=f"The Person Folder '{absolute}' is a link or junction and is not reused.",
            )
        if not stat.S_ISDIR(st.st_mode):
            return _FolderState(
                "not_directory",
                reason=f"The planned Person Folder '{absolute}' is occupied by something that is not a folder.",
            )
        return _FolderState(
            "directory",
            device=int(st.st_dev),
            inode=int(st.st_ino),
            actual_name=expected_name,
        )

    # The exact spelling is not listed. If the path still resolves (or is a
    # link), the slot is occupied by a differently spelled alias.
    if os.path.lexists(absolute):
        folded = [
            name for name in names if os.path.normcase(name) == os.path.normcase(expected_name)
        ]
        occupant = ", ".join(repr(name) for name in folded) if folded else repr(expected_name)
        return _FolderState(
            "wrong_spelling",
            actual_name=folded[0] if folded else "",
            reason=(
                f"The planned Person Folder '{absolute}' resolves to an entry spelled "
                f"{occupant}, not {expected_name!r}; a differently spelled folder is not reused "
                "and no case-only suffix is invented."
            ),
        )
    return _FolderState("missing")


def _day_folder_name_part(folder_prefix: str, recording_day: datetime.date) -> str:
    return day_folders.day_folder_name(folder_prefix, recording_day)


class RecordingClaimBook:
    """The durable per-day claim book for one Clips folder and prefix."""

    def __init__(self, output_dir: str, folder_prefix: str = ""):
        self._output_dir = os.path.abspath(output_dir)
        self._folder_prefix = folder_prefix or ""
        self._root = os.path.join(self._output_dir, CLAIMS_FOLDER_NAME)

    # ------------------------------------------------------------------
    # Read-only questions used by the farm before allocating a name
    # ------------------------------------------------------------------

    @property
    def root(self) -> str:
        return self._root

    def day_key(self, recording_day: datetime.date) -> str:
        date_text = recording_day.strftime(day_folders.DAY_FOLDER_DATE_FORMAT)
        prefix_key = _sha256(self._folder_prefix)[:12]
        return f"{date_text}-{prefix_key}"

    def _day_dir(self, recording_day: datetime.date) -> str:
        return os.path.join(self._root, self.day_key(recording_day))

    def _users_dir(self, recording_day: datetime.date) -> str:
        return os.path.join(self._day_dir(recording_day), "users")

    def _clips_dir(self, recording_day: datetime.date) -> str:
        return os.path.join(self._day_dir(recording_day), "clips")

    def _claim_file(self, recording_day: datetime.date, username: str) -> str:
        return os.path.join(
            self._users_dir(recording_day), _sha256(username) + ".json"
        )

    def _day_folder_path(self, recording_day: datetime.date) -> str:
        return os.path.abspath(
            day_folders.day_folder_path(
                self._output_dir, self._folder_prefix, recording_day
            )
        )

    def _expected_folder_path(self, recording_day: datetime.date, clean_name: str) -> str:
        return os.path.join(self._day_folder_path(recording_day), clean_name)

    def lookup(
        self, recording_day: datetime.date, username: str
    ) -> ClaimLookup:
        """Return the durable claim for one exact username, if it is readable."""
        path = self._claim_file(recording_day, username)
        if not os.path.lexists(path):
            return ClaimLookup(LOOKUP_MISSING)
        claim, problem = self._read_claim(
            path, recording_day, expected_username=username
        )
        if claim is None:
            return ClaimLookup(
                LOOKUP_INCOMPLETE,
                reason=f"The recording claim '{path}' for exact username {username!r} is incomplete: {problem}",
            )
        return ClaimLookup(LOOKUP_VALID, claim=claim)

    def claimed_clean_names(self, recording_day: datetime.date) -> Set[str]:
        """Return every exact Clean Name held by a readable claim that day."""
        names: Set[str] = set()
        users_dir = self._users_dir(recording_day)
        try:
            entries = list(os.scandir(users_dir))
        except OSError:
            return names
        for entry in entries:
            if not entry.name.endswith(".json"):
                continue
            claim, _problem = self._read_claim(
                entry.path, recording_day, expected_username=None
            )
            if claim is not None:
                names.add(claim.clean_name)
        return names

    # ------------------------------------------------------------------
    # Preparing and claiming a Person Folder
    # ------------------------------------------------------------------

    def prepare(
        self, recording_day: datetime.date, username: str, clean_name: str
    ) -> ClaimResult:
        """Return a valid claim for this exact username, creating one if safe.

        An existing readable claim wins and keeps its written Clean Name. With
        no claim, the requested folder must be absent or safely created; an
        existing folder without trusted ownership is held, never adopted.
        """
        if not isinstance(username, str) or not username:
            return ClaimResult(False, reason="The exact username is empty.")
        if not self._valid_clean_name(clean_name):
            return ClaimResult(
                False,
                reason=f"The planned Clean Name {clean_name!r} is not a safe single folder name.",
            )
        try:
            _ensure_directory(self._day_dir(recording_day))
            _ensure_directory(self._users_dir(recording_day))
            _ensure_directory(self._clips_dir(recording_day))
        except OSError as exc:
            return ClaimResult(
                False,
                reason=f"Could not create the recording claim bookkeeping under '{self._root}': {exc}",
            )

        with self._day_lock(recording_day) as acquired:
            if not acquired:
                return ClaimResult(
                    False,
                    reason=(
                        f"The recording claim bookkeeping for {recording_day} is busy; "
                        "try again shortly."
                    ),
                )
            try:
                return self._prepare_locked(recording_day, username, clean_name)
            except OSError as exc:
                return ClaimResult(
                    False,
                    reason=f"Could not prepare the Person Folder for {username!r}: {exc}",
                )

    def _prepare_locked(
        self, recording_day: datetime.date, username: str, clean_name: str
    ) -> ClaimResult:
        claim_path = self._claim_file(recording_day, username)
        own_claim: Optional[RecordingClaim] = None
        own_problem: Optional[str] = None
        if os.path.lexists(claim_path):
            own_claim, own_problem = self._read_claim(
                claim_path, recording_day, expected_username=username
            )
            if own_claim is None:
                return ClaimResult(
                    False,
                    reason=(
                        f"The recording claim '{claim_path}' for exact username "
                        f"{username!r} is incomplete: {own_problem}. The affected "
                        "folder is held."
                    ),
                )

        other_claims = self._other_valid_claims(recording_day, username)
        if own_claim is not None:
            return self._reuse_or_recreate(
                recording_day, username, own_claim, other_claims, claim_path
            )

        # No claim for this username: make sure no other exact username holds
        # the same written Clean Name that day before touching the filesystem.
        expected_folder = self._expected_folder_path(recording_day, clean_name)
        for other in other_claims:
            if other.clean_name == clean_name:
                return ClaimResult(
                    False,
                    reason=(
                        f"The Person Folder '{expected_folder}' is already claimed for "
                        f"exact username {other.username!r} on {recording_day}; "
                        f"{username!r} is held and no new suffix is invented."
                    ),
                )

        day_folder = self._day_folder_path(recording_day)
        try:
            self._ensure_day_folder(recording_day)
        except OSError as exc:
            return ClaimResult(
                False,
                reason=f"Could not create the folder '{day_folder}': {exc}",
            )

        state = _inspect_person_folder(expected_folder, clean_name)
        if state.kind == "directory":
            return ClaimResult(
                False,
                reason=(
                    f"The folder '{expected_folder}' already exists with no recorder claim "
                    f"for exact username {username!r}; it is held and not adopted."
                ),
            )
        if state.kind == "wrong_spelling":
            return ClaimResult(False, reason=state.reason)
        if state.kind == "unsafe":
            return ClaimResult(False, reason=state.reason)
        if state.kind == "not_directory":
            return ClaimResult(False, reason=state.reason)

        created = self._create_person_folder(
            expected_folder, clean_name, recording_day, username
        )
        if not created.ok:
            return created
        assert created.claim is not None
        claim = created.claim
        # Check that our new folder does not alias another claim's reserved
        # name on this filesystem. This catches case-insensitive aliases even
        # when the other claim's folder is currently absent (for example after
        # its finished folder was recycled).
        alias_problem = self._alias_with_other_claim(
            recording_day, claim, other_claims
        )
        if alias_problem is not None:
            try:
                os.rmdir(expected_folder)
            except OSError:
                pass
            return ClaimResult(False, reason=alias_problem)
        return self._write_new_claim(claim_path, claim, expected_folder)

    def _reuse_or_recreate(
        self,
        recording_day: datetime.date,
        username: str,
        claim: RecordingClaim,
        other_claims: List[RecordingClaim],
        claim_path: str,
    ) -> ClaimResult:
        folder_path = claim.folder_path
        state = _inspect_person_folder(folder_path, claim.clean_name)
        if state.kind == "directory":
            if (state.device, state.inode) != (
                claim.folder_device,
                claim.folder_inode,
            ):
                return ClaimResult(
                    False,
                    reason=(
                        f"The Person Folder '{folder_path}' claimed for {username!r} has a "
                        "different physical identity now; it was replaced and is held."
                    ),
                )
            return ClaimResult(True, claim=claim)
        if state.kind == "wrong_spelling":
            return ClaimResult(False, reason=state.reason)
        if state.kind == "unsafe":
            return ClaimResult(False, reason=state.reason)
        if state.kind == "not_directory":
            return ClaimResult(False, reason=state.reason)
        # The valid claim's original folder is gone (for example it was
        # recycled after cleanup). The claim still belongs to this exact
        # username; make a fresh folder for the same name and record its new
        # physical identity, unless another entry now occupies that slot.
        self._ensure_day_folder(recording_day)
        for other in other_claims:
            if other.clean_name == claim.clean_name:
                return ClaimResult(
                    False,
                    reason=(
                        f"The Person Folder '{folder_path}' is also claimed for exact "
                        f"username {other.username!r} on {recording_day}; it is held."
                    ),
                )
        created = self._create_person_folder(
            folder_path, claim.clean_name, recording_day, username
        )
        if not created.ok:
            return created
        new_claim = created.claim
        assert new_claim is not None
        alias_problem = self._alias_with_other_claim(
            recording_day, new_claim, other_claims
        )
        if alias_problem is not None:
            try:
                os.rmdir(folder_path)
            except OSError:
                pass
            return ClaimResult(False, reason=alias_problem)
        try:
            self._replace_claim(claim_path, new_claim)
        except OSError as exc:
            return ClaimResult(
                False,
                reason=(
                    f"Could not update the recording claim '{claim_path}' after recreating "
                    f"'{folder_path}': {exc}"
                ),
            )
        return ClaimResult(True, claim=new_claim)

    def _ensure_day_folder(self, recording_day: datetime.date) -> None:
        expected_name = _day_folder_name_part(self._folder_prefix, recording_day)
        day_folder = self._day_folder_path(recording_day)
        state = _inspect_person_folder(day_folder, expected_name)
        if state.kind == "wrong_spelling":
            raise OSError(state.reason)
        if state.kind == "unsafe":
            raise OSError(state.reason)
        if state.kind == "not_directory":
            raise OSError(state.reason)
        if state.kind == "missing":
            _ensure_directory(self._output_dir)
            os.mkdir(day_folder)
        elif state.kind == "directory":
            pass

    def _create_person_folder(
        self,
        folder_path: str,
        clean_name: str,
        recording_day: datetime.date,
        username: str,
    ) -> ClaimResult:
        try:
            os.makedirs(folder_path, exist_ok=False)
        except FileExistsError:
            return ClaimResult(
                False,
                reason=(
                    f"The folder '{folder_path}' already exists with no recorder claim "
                    "for this exact username; it is held and not adopted."
                ),
            )
        except OSError as exc:
            return ClaimResult(
                False,
                reason=f"Could not create the folder '{folder_path}': {exc}",
            )
        state = _inspect_person_folder(folder_path, clean_name)
        if state.kind != "directory" or state.actual_name != clean_name:
            try:
                os.rmdir(folder_path)
            except OSError:
                pass
            return ClaimResult(
                False,
                reason=state.reason
                or f"The folder '{folder_path}' was not created with its exact spelling.",
            )
        return ClaimResult(
            True,
            claim=RecordingClaim(
                username=username,
                clean_name=clean_name,
                recording_day=recording_day,
                folder_path=folder_path,
                folder_device=state.device,
                folder_inode=state.inode,
            ),
        )

    def _alias_with_other_claim(
        self,
        recording_day: datetime.date,
        claim: RecordingClaim,
        other_claims: List[RecordingClaim],
    ) -> Optional[str]:
        for other in other_claims:
            if other.username == claim.username:
                continue
            if other.clean_name == claim.clean_name:
                return (
                    f"The Person Folder '{claim.folder_path}' is also claimed for exact "
                    f"username {other.username!r} on {recording_day}; it is held."
                )
            other_path = self._expected_folder_path(recording_day, other.clean_name)
            if os.path.lexists(other_path):
                try:
                    same = os.path.samefile(other_path, claim.folder_path)
                except OSError:
                    same = False
                if same:
                    return (
                        f"The new Person Folder '{claim.folder_path}' aliases the folder "
                        f"'{other_path}' claimed for exact username {other.username!r}; "
                        "it is held."
                    )
        return None

    def _write_new_claim(
        self, claim_path: str, claim: RecordingClaim, folder_path: str
    ) -> ClaimResult:
        payload = self._payload(claim)
        try:
            self._write_new_json(claim_path, payload)
        except FileExistsError:
            existing, problem = self._read_claim(
                claim_path, claim.recording_day, expected_username=claim.username
            )
            if existing is not None:
                return ClaimResult(True, claim=existing)
            return ClaimResult(
                False,
                reason=f"The recording claim '{claim_path}' appeared incomplete: {problem}",
            )
        except OSError as exc:
            # Roll back only the empty folder this operation just created.
            try:
                os.rmdir(folder_path)
            except OSError:
                pass
            return ClaimResult(
                False,
                reason=f"Could not write the recording claim '{claim_path}': {exc}",
            )
        return ClaimResult(True, claim=claim)

    def _replace_claim(self, claim_path: str, claim: RecordingClaim) -> None:
        payload = self._payload(claim)
        directory = os.path.dirname(claim_path)
        temp = os.path.join(directory, f".tmp-{_sha256(claim.username + str(time.time_ns()))}")
        data = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.replace(temp, claim_path)
        finally:
            if os.path.lexists(temp):
                try:
                    os.unlink(temp)
                except OSError:
                    pass

    def _write_new_json(self, path: str, payload: dict) -> None:
        if os.path.lexists(path):
            raise FileExistsError(path)
        directory = os.path.dirname(path)
        temp = os.path.join(
            directory, f".tmp-{_sha256(path + str(time.time_ns()))}"
        )
        data = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.rename(temp, path)
        except FileExistsError:
            raise
        finally:
            if os.path.lexists(temp):
                try:
                    os.unlink(temp)
                except OSError:
                    pass

    def _payload(self, claim: RecordingClaim) -> dict:
        return {
            "version": CLAIM_FORMAT_VERSION,
            "username": claim.username,
            "clean_name": claim.clean_name,
            "recording_day": claim.recording_day.isoformat(),
            "folder_path": claim.folder_path,
            "folder_device": claim.folder_device,
            "folder_inode": claim.folder_inode,
        }

    def _other_valid_claims(
        self, recording_day: datetime.date, username: str
    ) -> List[RecordingClaim]:
        claims: List[RecordingClaim] = []
        users_dir = self._users_dir(recording_day)
        try:
            entries = list(os.scandir(users_dir))
        except OSError:
            return claims
        for entry in entries:
            if not entry.name.endswith(".json"):
                continue
            claim, _problem = self._read_claim(
                entry.path, recording_day, expected_username=None
            )
            if claim is not None and claim.username != username:
                claims.append(claim)
        return claims

    def _read_claim(
        self,
        path: str,
        recording_day: datetime.date,
        expected_username: Optional[str],
    ) -> Tuple[Optional[RecordingClaim], str]:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return None, f"the record could not be read ({exc})"
        if not isinstance(payload, dict):
            return None, "the record is not a JSON object"
        if payload.get("version") != CLAIM_FORMAT_VERSION:
            return None, "the record version is missing or unknown"
        username = payload.get("username")
        clean_name = payload.get("clean_name")
        day_text = payload.get("recording_day")
        folder_path = payload.get("folder_path")
        device = payload.get("folder_device")
        inode = payload.get("folder_inode")
        if not isinstance(username, str) or not username:
            return None, "the exact username is missing"
        if expected_username is not None and username != expected_username:
            return None, "the stored exact username does not match this person"
        if not isinstance(clean_name, str) or not self._valid_clean_name(clean_name):
            return None, "the stored Clean Name is not a safe single folder name"
        if not isinstance(day_text, str):
            return None, "the Recording Day is missing"
        try:
            stored_day = datetime.date.fromisoformat(day_text)
        except ValueError:
            return None, "the Recording Day is not a valid date"
        if stored_day != recording_day:
            return None, "the Recording Day does not match this folder's day"
        if not isinstance(folder_path, str) or not folder_path:
            return None, "the Person Folder path is missing"
        if os.path.basename(os.path.normpath(folder_path)) != clean_name:
            return None, "the stored Person Folder path does not match the Clean Name"
        expected_folder = self._expected_folder_path(recording_day, clean_name)
        if os.path.normcase(os.path.abspath(folder_path)) != os.path.normcase(
            expected_folder
        ):
            return None, "the stored Person Folder path is not the planned folder"
        if isinstance(device, bool) or not isinstance(device, int):
            return None, "the folder physical identity is missing"
        if isinstance(inode, bool) or not isinstance(inode, int):
            return None, "the folder physical identity is missing"
        return (
            RecordingClaim(
                username=username,
                clean_name=clean_name,
                recording_day=stored_day,
                folder_path=expected_folder,
                folder_device=device,
                folder_inode=inode,
            ),
            "",
        )

    @staticmethod
    def _valid_clean_name(clean_name: str) -> bool:
        if not isinstance(clean_name, str) or not clean_name:
            return False
        if clean_name in (".", ".."):
            return False
        if any(character in clean_name for character in '\\/:*?"<>|'):
            return False
        if any(ord(character) < 32 or ord(character) == 127 for character in clean_name):
            return False
        if clean_name != clean_name.strip():
            return False
        if clean_name.endswith((".", " ")):
            return False
        return True

    # ------------------------------------------------------------------
    # Verification before each spawn
    # ------------------------------------------------------------------

    def verify(self, claim: RecordingClaim) -> Tuple[bool, str]:
        """Return whether *claim* still matches its durable record and folder."""
        claim_path = self._claim_file(claim.recording_day, claim.username)
        if not os.path.lexists(claim_path):
            return False, f"The recording claim for exact username {claim.username!r} is missing."
        stored, problem = self._read_claim(
            claim_path, claim.recording_day, expected_username=claim.username
        )
        if stored is None:
            return False, f"The recording claim for {claim.username!r} is incomplete: {problem}"
        if stored != claim:
            return (
                False,
                f"The recording claim for {claim.username!r} changed on disk; this run is held.",
            )
        state = _inspect_person_folder(claim.folder_path, claim.clean_name)
        if state.kind != "directory":
            return False, state.reason or (
                f"The Person Folder '{claim.folder_path}' is missing; recording is held."
            )
        if (state.device, state.inode) != (claim.folder_device, claim.folder_inode):
            return (
                False,
                f"The Person Folder '{claim.folder_path}' was replaced; recording is held.",
            )
        return True, ""

    # ------------------------------------------------------------------
    # First-Clip filename reservation
    # ------------------------------------------------------------------

    @staticmethod
    def _clip_reservation_key(folder: str, filename: str) -> str:
        """Return the key for one exact physical Clip slot.

        The parent path keeps its letter case so case-variant sibling Person
        Folders that the storage can keep apart do not share reservations. Only
        the drive letter (which Windows never treats as case-sensitive) and
        the leaf filename (within one already-owned folder) are normalized.
        """
        absolute_folder = os.path.normpath(os.path.abspath(folder))
        drive, rest = os.path.splitdrive(absolute_folder)
        if os.name == "nt":
            drive = drive.upper()
        return _sha256(drive + rest + "\0" + filename.casefold())

    def reserve_clip(
        self,
        recording_day: datetime.date,
        folder: str,
        filename: str,
        owner: str,
        username: str = "",
    ) -> ClaimResult:
        """Reserve one exact Clip filename without overwriting existing footage."""
        if not filename or os.path.basename(filename) != filename:
            return ClaimResult(False, reason=f"The planned Clip name {filename!r} is not a single file name.")
        absolute_folder = os.path.abspath(folder)
        clip_path = os.path.join(absolute_folder, filename)
        try:
            _ensure_directory(self._day_dir(recording_day))
            _ensure_directory(self._clips_dir(recording_day))
        except OSError as exc:
            return ClaimResult(
                False,
                reason=f"Could not create the recording claim bookkeeping under '{self._root}': {exc}",
            )

        key = self._clip_reservation_key(folder, filename)
        reservation_path = os.path.join(self._clips_dir(recording_day), key + ".json")
        with self._day_lock(recording_day) as acquired:
            if not acquired:
                return ClaimResult(
                    False,
                    reason=(
                        f"The recording claim bookkeeping for {recording_day} is busy; "
                        "try again shortly."
                    ),
                )
            if os.path.lexists(clip_path):
                return ClaimResult(
                    False,
                    reason=(
                        f"The Clip file '{clip_path}' already exists; refusing to overwrite "
                        "existing footage."
                    ),
                )
            if os.path.lexists(reservation_path):
                try:
                    with open(reservation_path, "r", encoding="utf-8") as handle:
                        record = json.load(handle)
                except (OSError, ValueError, json.JSONDecodeError):
                    record = {}
                if isinstance(record, dict) and record.get("owner") == owner:
                    # Same run reconnecting before a file appeared: allowed.
                    return ClaimResult(True)
                return ClaimResult(
                    False,
                    reason=(
                        f"The Clip file '{clip_path}' is already reserved by another "
                        "recording; refusing to overwrite existing footage."
                    ),
                )
            record = {
                "version": CLAIM_FORMAT_VERSION,
                "owner": owner,
                "username": username,
                "clip_path": clip_path,
                "filename": filename,
            }
            try:
                self._write_new_json(reservation_path, record)
            except FileExistsError:
                return ClaimResult(
                    False,
                    reason=(
                        f"The Clip file '{clip_path}' was just reserved by another "
                        "recording; refusing to overwrite existing footage."
                    ),
                )
            except OSError as exc:
                return ClaimResult(
                    False,
                    reason=f"Could not reserve the Clip file '{clip_path}': {exc}",
                )
            return ClaimResult(True)

    # ------------------------------------------------------------------
    # Locking
    # ------------------------------------------------------------------

    @contextmanager
    def _day_lock(self, recording_day: datetime.date):
        lock_path = os.path.join(self._day_dir(recording_day), "lock")
        key = os.path.normcase(os.path.abspath(lock_path))
        with _THREAD_LOCKS_GUARD:
            thread_lock = _THREAD_LOCKS.get(key)
            if thread_lock is None:
                thread_lock = threading.Lock()
                _THREAD_LOCKS[key] = thread_lock
        acquired_thread = thread_lock.acquire(timeout=LOCK_WAIT_SECONDS)
        if not acquired_thread:
            yield False
            return
        fd = None
        try:
            try:
                fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            except OSError:
                yield False
                return
            if not self._acquire_file_lock(fd):
                yield False
                return
            try:
                yield True
            finally:
                self._release_file_lock(fd)
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            thread_lock.release()

    @staticmethod
    def _acquire_file_lock(fd: int) -> bool:
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    return True
                except OSError:
                    if time.monotonic() >= deadline:
                        return False
                    time.sleep(LOCK_POLL_SECONDS)
        import fcntl

        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except OSError:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(LOCK_POLL_SECONDS)

    @staticmethod
    def _release_file_lock(fd: int) -> None:
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
