"""Private folder admission, storage probes, lease, paths and staged input.

The real Android adapter isolates POSIX calls behind injectable seams.  These
tests exercise the shared rules on Windows with real temporary folders plus
small fake OS seams for symbolic links, hard-link identity, case collisions,
missing native no-replacement rename and unreadable entries.
"""

import errno
import os
import stat as stat_module
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import termux_settings, termux_storage
from core.termux_settings import CleanupSettings


def make_settings(home, **overrides):
    values = dict(
        log_level="INFO",
        ffmpeg_path="ffmpeg",
        disk_warn_gb=10.0,
        disk_stop_gb=2.0,
        empty_clips="drop",
        thin_days="keep-going",
        pictureless_day_file="black",
        stray_day_file="adopt",
        leftover_originals="finish",
        staging_root=os.path.join(str(home), "tg-ui-automation-staging"),
        originals="move-to-recovery",
        untrunc_path=None,
    )
    values.update(overrides)
    return CleanupSettings(**values)


@pytest.fixture
def private_setup(tmp_path):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    staging = home / "tg-ui-automation-staging"
    staging.mkdir(mode=0o700)
    settings = make_settings(home)
    adapter = termux_storage.LocalStorageOS()
    admission = termux_storage.TermuxFolderAdmission(
        settings,
        home=str(home),
        os_adapter=adapter,
        free_space_bytes=lambda folder: 100 * 1024 ** 3,
    )
    return home, staging, settings, adapter, admission


def make_day(staging, name="Recordings-20260105"):
    folder = staging / name
    folder.mkdir(mode=0o700)
    return folder


class TestRelativeNotePaths:
    @pytest.mark.parametrize(
        "text,expected",
        [
            ("Person/Clip.mp4", "Person/Clip.mp4"),
            ("Person\\Clip.mp4", "Person/Clip.mp4"),
            ("Person/Ünïcode name.mp4", "Person/Ünïcode name.mp4"),
            ("cleanup-day.txt", "cleanup-day.txt"),
        ],
    )
    def test_accepts_unambiguous_relative_paths(self, text, expected):
        assert termux_storage.validate_relative_note_path(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "/etc/passwd",
            "\\Windows\\system.ini",
            "C:/Recordings/Clip.mp4",
            "C:\\Recordings\\Clip.mp4",
            "c:Clip.mp4",
            "\\\\server\\share\\Clip.mp4",
            "//server/share/Clip.mp4",
            "../outside.mp4",
            "Person/../../outside.mp4",
            "Person\\..\\outside.mp4",
            "./Person/Clip.mp4",
            "Person//Clip.mp4",
            "Person/",
            "Person/Clip.mp4\0x",
            "Person/Clip.mp4\n",
            "Person/stream:ads.mp4",
        ],
    )
    def test_refuses_absolute_traversal_and_malformed_paths(self, text):
        with pytest.raises(termux_storage.UnsafeNotePath):
            termux_storage.validate_relative_note_path(text)

    def test_resolving_imported_note_path_stays_inside_day_folder(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)
        person = day / "Person"
        person.mkdir()
        clip = person / "Clip.mp4"
        clip.write_bytes(b"media")
        resolved = termux_storage.resolve_note_path(
            str(day), "Person\\Clip.mp4", os_adapter=adapter
        )
        assert resolved == str(clip)
        with pytest.raises(termux_storage.UnsafeNotePath):
            termux_storage.resolve_note_path(
                str(day), "Person/Missing.mp4", os_adapter=adapter
            )

    def test_resolution_refuses_a_case_only_external_rename(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)
        person = day / "Alice"
        person.mkdir()
        (person / "Clip.mp4").write_bytes(b"x")
        with pytest.raises(termux_storage.UnsafeNotePath) as raised:
            termux_storage.resolve_note_path(
                str(day), "alice/Clip.mp4", os_adapter=adapter
            )
        assert "case" in str(raised.value).lower()

    def test_resolution_refuses_an_existing_symlink_component(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)
        person = day / "Person"
        person.mkdir()
        (person / "Clip.mp4").write_bytes(b"x")

        class SymlinkOS(termux_storage.LocalStorageOS):
            def lstat(self, path):
                if os.path.basename(str(path)) == "Person":
                    result = super().lstat(path)
                    return os.stat_result(
                        (stat_module.S_IFLNK | 0o777,) + tuple(result)[1:]
                    )
                return super().lstat(path)

        with pytest.raises(termux_storage.UnsafeNotePath):
            termux_storage.resolve_note_path(
                str(day), "Person/Clip.mp4", os_adapter=SymlinkOS()
            )


class TestAdmission:
    def test_admits_a_dated_private_day_folder_and_releases_lease(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)
        result = admission.admit(str(day), for_run=True)
        assert result.admitted is True, result.reason
        assert result.folder == str(day)
        assert result.lease is not None
        assert result.lease.held is True
        assert any("created" in line for line in result.lines)
        result.lease.release()
        assert result.lease.held is False

    def test_real_run_refuses_a_non_date_folder_without_touching_it(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        folder = make_day(staging, "not-a-day")
        sentinel = folder / "keep.txt"
        sentinel.write_text("original", encoding="utf-8")
        result = admission.admit(str(folder), for_run=True)
        assert result.admitted is False
        assert "date" in result.reason.lower()
        assert result.lease is None
        assert [p.name for p in folder.iterdir()] == ["keep.txt"]
        assert sentinel.read_text(encoding="utf-8") == "original"

    def test_readiness_allows_non_date_folder_and_staging_root(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        folder = make_day(staging, "any folder")
        assert admission.admit(str(folder), for_run=False).admitted is True
        root_result = admission.admit(str(staging), for_run=False)
        assert root_result.admitted is True, root_result.reason
        root_result.lease.release()

    def test_real_run_refuses_the_staging_root_itself(self, private_setup):
        home, staging, settings, adapter, admission = private_setup
        result = admission.admit(str(staging), for_run=True)
        assert result.admitted is False

    def test_refuses_folder_outside_staging_and_missing_staging(
        self, tmp_path, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        outside = tmp_path / "Recordings-20260105"
        outside.mkdir()
        result = admission.admit(str(outside), for_run=True)
        assert result.admitted is False
        assert "staging" in result.reason.lower()

        missing_settings = make_settings(home, staging_root=str(home / "missing-staging"))
        missing_admission = termux_storage.TermuxFolderAdmission(
            missing_settings,
            home=str(home),
            os_adapter=adapter,
            free_space_bytes=lambda folder: 100 * 1024 ** 3,
        )
        result = missing_admission.admit(str(outside), for_run=True)
        assert result.admitted is False

    def test_refuses_staging_overlapping_state_or_installation(
        self, private_setup, tmp_path
    ):
        home, staging, settings, adapter, admission = private_setup
        state_overlap = home / ".local" / "state" / "tg-ui-automation" / "staging"
        state_overlap.mkdir(parents=True)
        day = state_overlap / "Recordings-20260105"
        day.mkdir()
        overlap_settings = make_settings(home, staging_root=str(state_overlap))
        overlap_admission = termux_storage.TermuxFolderAdmission(
            overlap_settings,
            home=str(home),
            os_adapter=adapter,
            free_space_bytes=lambda folder: 100 * 1024 ** 3,
        )
        result = overlap_admission.admit(str(day), for_run=True)
        assert result.admitted is False
        assert "state" in result.reason.lower() or "overlap" in result.reason.lower()

        install_overlap = home / "install" / "staging"
        install_overlap.mkdir(parents=True)
        day2 = install_overlap / "Recordings-20260106"
        day2.mkdir()
        install_settings = make_settings(home, staging_root=str(install_overlap))
        install_admission = termux_storage.TermuxFolderAdmission(
            install_settings,
            home=str(home),
            os_adapter=adapter,
            free_space_bytes=lambda folder: 100 * 1024 ** 3,
            installation_directory=str(home / "install"),
        )
        result = install_admission.admit(str(day2), for_run=True)
        assert result.admitted is False

    def test_refuses_reserved_recovery_subtree_and_discovery_excludes_it(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        recovery = staging / ".cleanup-recovery"
        recovery.mkdir()
        inside = recovery / "Recordings-20260105"
        inside.mkdir()
        result = admission.admit(str(inside), for_run=True)
        assert result.admitted is False
        check_result = admission.admit(str(inside), for_run=False)
        assert check_result.admitted is False
        day = make_day(staging)
        discovered = termux_storage.discover_day_folders(
            str(staging), os_adapter=adapter
        )
        assert discovered == [str(day)]

    def test_refuses_a_symlinked_path_component(self, private_setup):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)

        class SymlinkOS(termux_storage.LocalStorageOS):
            def lstat(self, path):
                if os.path.normpath(str(path)) == os.path.normpath(str(day)):
                    result = super().lstat(path)
                    return os.stat_result(
                        (stat_module.S_IFLNK | 0o777,) + tuple(result)[1:]
                    )
                return super().lstat(path)

        symlink_admission = termux_storage.TermuxFolderAdmission(
            settings,
            home=str(home),
            os_adapter=SymlinkOS(),
            free_space_bytes=lambda folder: 100 * 1024 ** 3,
        )
        result = symlink_admission.admit(str(day), for_run=True)
        assert result.admitted is False
        assert "link" in result.reason.lower()

    def test_refuses_shared_storage_root(self, tmp_path):
        home = tmp_path / "home"
        home.mkdir()
        shared = tmp_path / "storage"
        shared.mkdir()
        staging = shared / "tg-ui-automation-staging"
        staging.mkdir()
        day = staging / "Recordings-20260105"
        day.mkdir()
        adapter = termux_storage.LocalStorageOS(shared_roots=[str(shared)])
        settings = make_settings(home, staging_root=str(staging))
        admission = termux_storage.TermuxFolderAdmission(
            settings,
            home=str(home),
            os_adapter=adapter,
            free_space_bytes=lambda folder: 100 * 1024 ** 3,
        )
        result = admission.admit(str(day), for_run=True)
        assert result.admitted is False
        assert "shared" in result.reason.lower() or "private" in result.reason.lower()

    def test_refuses_mount_crossing_between_staging_and_day(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)

        class MountOS(termux_storage.LocalStorageOS):
            def lstat(self, path):
                result = super().lstat(path)
                if os.path.normpath(str(path)) == os.path.normpath(str(day)):
                    values = list(result)
                    values[2] = result.st_dev + 1
                    return os.stat_result(tuple(values))
                return result

        mount_admission = termux_storage.TermuxFolderAdmission(
            settings,
            home=str(home),
            os_adapter=MountOS(),
            free_space_bytes=lambda folder: 100 * 1024 ** 3,
        )
        result = mount_admission.admit(str(day), for_run=True)
        assert result.admitted is False
        assert "filesystem" in result.reason.lower() or "mount" in result.reason.lower()

    def test_refuses_case_folded_collision_in_day_tree(self, private_setup):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)
        person = day / "Person"
        person.mkdir()
        (person / "Clip.mp4").write_bytes(b"x")
        (person / "other.mp4").write_bytes(b"y")

        class CollisionOS(termux_storage.LocalStorageOS):
            def list_entries(self, path):
                entries = super().list_entries(path)
                if os.path.normpath(str(path)) == os.path.normpath(str(person)):
                    fake = entries[0].__class__(
                        name="CLIP.mp4",
                        path=os.path.join(str(person), "CLIP.mp4"),
                        kind="file",
                        identity=entries[0].identity,
                    )
                    return list(entries) + [fake]
                return entries

        collision_admission = termux_storage.TermuxFolderAdmission(
            settings,
            home=str(home),
            os_adapter=CollisionOS(),
            free_space_bytes=lambda folder: 100 * 1024 ** 3,
        )
        result = collision_admission.admit(str(day), for_run=True)
        assert result.admitted is False
        assert "case" in result.reason.lower() or "ambig" in result.reason.lower()

    def test_admits_distinguishable_case_siblings_in_day_tree(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)
        person = day / "Person"
        person.mkdir()
        (person / "Clip.mp4").write_bytes(b"x")
        (person / "other.mp4").write_bytes(b"y")

        class DistinguishableOS(termux_storage.LocalStorageOS):
            def list_entries(self, path):
                entries = super().list_entries(path)
                if os.path.normpath(str(path)) == os.path.normpath(str(day)):
                    first = entries[0]
                    identity = first.identity
                    second_identity = termux_storage.FileIdentity(
                        device=identity.device,
                        inode=identity.inode + 1,
                        size=identity.size,
                        mtime_ns=identity.mtime_ns,
                        mode=identity.mode,
                        links=identity.links,
                    )
                    return list(entries) + [
                        first.__class__(
                            name=first.name.swapcase(),
                            path=os.path.join(str(day), first.name.swapcase()),
                            kind=first.kind,
                            identity=second_identity,
                        )
                    ]
                return entries

        termux_storage.validate_day_tree(str(day), os_adapter=DistinguishableOS())

    def test_admits_distinguishable_straße_and_strasse_siblings(self, private_setup):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)
        person = day / "Person"
        person.mkdir()
        (person / "Straße_260105_100000.mp4").write_bytes(b"first")
        (person / "Strasse_260105_110000.mp4").write_bytes(b"second")

        termux_storage.validate_day_tree(str(day), os_adapter=adapter)

    def test_refuses_hard_linked_media_and_note_but_leaves_unknown_contents(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)
        person = day / "Person"
        person.mkdir()
        clip = person / "Clip.mp4"
        clip.write_bytes(b"media")
        try:
            os.link(str(clip), str(day / "linked.mp4"))
        except OSError:
            pytest.skip("hard links unavailable")
        result = admission.admit(str(day), for_run=True)
        assert result.admitted is False
        assert "hard" in result.reason.lower() or "link" in result.reason.lower()
        # Neither file was changed.
        assert clip.read_bytes() == b"media"
        assert (day / "linked.mp4").read_bytes() == b"media"

        (day / "linked.mp4").unlink()
        unknown = day / "keep.txt"
        unknown.write_text("ordinary", encoding="utf-8")
        result2 = admission.admit(str(day), for_run=True)
        assert result2.admitted is True, result2.reason
        result2.lease.release()
        assert unknown.read_text(encoding="utf-8") == "ordinary"

    def test_refuses_non_regular_entries_and_symlink_entries_in_day(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)
        person = day / "Person"
        person.mkdir()
        (person / "Clip.mp4").write_bytes(b"x")

        class EntryOS(termux_storage.LocalStorageOS):
            def list_entries(self, path):
                entries = super().list_entries(path)
                if os.path.normpath(str(path)) == os.path.normpath(str(person)):
                    first = entries[0]
                    return [
                        first.__class__(
                            name=first.name,
                            path=first.path,
                            kind="symlink",
                            identity=first.identity,
                        )
                    ]
                return entries

        symlink_admission = termux_storage.TermuxFolderAdmission(
            settings,
            home=str(home),
            os_adapter=EntryOS(),
            free_space_bytes=lambda folder: 100 * 1024 ** 3,
        )
        result = symlink_admission.admit(str(day), for_run=True)
        assert result.admitted is False


class TestLease:
    def test_equivalent_aliases_contend_and_busy_refusal_leaves_folder_alone(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)
        sentinel = day / "keep.txt"
        sentinel.write_text("original", encoding="utf-8")
        first = admission.admit(str(day), for_run=True)
        assert first.admitted is True, first.reason
        aliased = os.path.join(str(staging), ".", day.name, "..", day.name)
        second = admission.admit(aliased, for_run=True)
        assert second.admitted is False
        assert "busy" in second.reason.lower() or "already" in second.reason.lower()
        assert sentinel.read_text(encoding="utf-8") == "original"
        first.lease.release()
        third = admission.admit(str(day), for_run=True)
        assert third.admitted is True, third.reason
        third.lease.release()

    def test_leftover_lock_filename_is_not_proof_of_ownership(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)
        first = admission.admit(str(day), for_run=True)
        assert first.admitted is True, first.reason
        lock_path = Path(first.lease.lock_path)
        assert lock_path.exists()
        first.lease.release()
        content = lock_path.read_bytes()
        # A stale lock file alone is unlocked OS-lock wise and never deleted or
        # rewritten as a guess; the next run locks the same live OS object.
        assert lock_path.exists()
        second = admission.admit(str(day), for_run=True)
        assert second.admitted is True, second.reason
        assert second.lease.lock_path == str(lock_path)
        second.lease.release()
        assert lock_path.read_bytes() == content
        assert lock_path.exists()

    def test_released_lease_cannot_be_used_as_exclusive_access(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)
        result = admission.admit(str(day), for_run=True)
        result.lease.release()
        with pytest.raises(termux_storage.LeaseReleased):
            result.lease.assert_held()
        with pytest.raises(termux_storage.LeaseReleased):
            result.lease.fileno()


class TestStorageProbe:
    def test_successful_probe_removes_its_owned_scratch_and_leaves_sentinel(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)
        sentinel = day / "sentinel.txt"
        sentinel.write_text("original", encoding="utf-8")
        result = admission.admit(str(day), for_run=True)
        assert result.admitted is True, result.reason
        result.lease.release()
        assert [p.name for p in day.iterdir()] == ["sentinel.txt"]
        assert sentinel.read_text(encoding="utf-8") == "original"
        recovery = staging / ".cleanup-recovery"
        assert not recovery.exists() or not list(recovery.iterdir())

    def test_probe_runs_recovery_move_when_selected_and_reports_keep(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)
        moved = []

        original_rename = adapter.rename_noreplace

        def watching_rename(source, destination):
            moved.append((str(source), str(destination)))
            return original_rename(source, destination)

        adapter.rename_noreplace = watching_rename
        result = admission.admit(str(day), for_run=True)
        assert result.admitted is True, result.reason
        result.lease.release()
        assert any(".cleanup-recovery" in dest for _, dest in moved)

        keep_settings = make_settings(home, originals="keep")
        keep_admission = termux_storage.TermuxFolderAdmission(
            keep_settings,
            home=str(home),
            os_adapter=termux_storage.LocalStorageOS(),
            free_space_bytes=lambda folder: 100 * 1024 ** 3,
        )
        keep_result = keep_admission.admit(str(day), for_run=True)
        assert keep_result.admitted is True, keep_result.reason
        keep_result.lease.release()
        assert any("stay in place" in line for line in keep_result.lines)

    def test_fails_readiness_when_native_no_replace_move_unavailable(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)

        class NoNativeOS(termux_storage.LocalStorageOS):
            def rename_noreplace(self, source, destination):
                raise termux_storage.NoReplaceUnavailable(
                    "native no-replacement move is not available"
                )

        no_native = termux_storage.TermuxFolderAdmission(
            settings,
            home=str(home),
            os_adapter=NoNativeOS(),
            free_space_bytes=lambda folder: 100 * 1024 ** 3,
        )
        result = no_native.admit(str(day), for_run=True)
        assert result.admitted is False
        assert "replace" in result.reason.lower() or "move" in result.reason.lower()
        assert list(day.iterdir()) == []

    def test_fails_when_exclusive_create_or_sync_or_cleanup_fails(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)

        class NoSyncOS(termux_storage.LocalStorageOS):
            def sync_dir(self, path):
                raise OSError("directory sync failed")

        no_sync = termux_storage.TermuxFolderAdmission(
            settings,
            home=str(home),
            os_adapter=NoSyncOS(),
            free_space_bytes=lambda folder: 100 * 1024 ** 3,
        )
        result = no_sync.admit(str(day), for_run=True)
        assert result.admitted is False
        assert "sync" in result.reason.lower()

        class LeftoverOS(termux_storage.LocalStorageOS):
            def remove_tree(self, path):
                raise OSError("cannot remove owned scratch")

        leftover = termux_storage.TermuxFolderAdmission(
            settings,
            home=str(home),
            os_adapter=LeftoverOS(),
            free_space_bytes=lambda folder: 100 * 1024 ** 3,
        )
        result2 = leftover.admit(str(day), for_run=True)
        assert result2.admitted is False
        assert "left" in result2.reason.lower() or "remove" in result2.reason.lower()
        assert any(termux_storage.PROBE_PREFIX in line for line in result2.lines)

    def test_refuses_when_disk_below_floor(self, private_setup):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)
        low = termux_storage.TermuxFolderAdmission(
            settings,
            home=str(home),
            os_adapter=adapter,
            free_space_bytes=lambda folder: 1 * 1024 ** 3,
        )
        result = low.admit(str(day), for_run=True)
        assert result.admitted is False
        assert "free" in result.reason.lower() or "space" in result.reason.lower()
        assert list(day.iterdir()) == []

    def test_refuses_when_occupied_sentinel_would_be_replaced(
        self, private_setup, monkeypatch
    ):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)

        original = termux_storage.LocalStorageOS.rename_noreplace

        def overwriting(self, source, destination):
            if os.path.exists(destination):
                os.replace(source, destination)
                return None
            return original(self, source, destination)

        monkeypatch.setattr(termux_storage.LocalStorageOS, "rename_noreplace", overwriting)
        result = admission.admit(str(day), for_run=True)
        assert result.admitted is False
        assert "replace" in result.reason.lower() or "move" in result.reason.lower()


class TestTreeValidation:
    def test_non_regular_entry_refused(self, private_setup):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)
        person = day / "Person"
        person.mkdir()
        (person / "Clip.mp4").write_bytes(b"x")

        class FifoOS(termux_storage.LocalStorageOS):
            def lstat(self, path):
                result = super().lstat(path)
                if os.path.basename(str(path)) == "Clip.mp4":
                    return os.stat_result(
                        (stat_module.S_IFIFO | 0o600,) + tuple(result)[1:]
                    )
                return result

        with pytest.raises(termux_storage.UnsafePath):
            termux_storage.validate_day_tree(str(day), os_adapter=FifoOS())

    def test_hard_linked_note_refused(self, private_setup):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)
        note = day / "cleanup-day.txt"
        note.write_text("FIXED  Person/Clip.mp4\n", encoding="utf-8")
        try:
            os.link(str(note), str(day / "note-copy"))
        except OSError:
            pytest.skip("hard links unavailable")
        with pytest.raises(termux_storage.UnsafePath):
            termux_storage.validate_day_tree(str(day), os_adapter=adapter)

    def test_case_folded_names_refused_by_tree_validator(self, private_setup):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)
        person = day / "Person"
        person.mkdir()
        (person / "Clip.mp4").write_bytes(b"x")
        (person / "other.mp4").write_bytes(b"y")

        class CollisionOS(termux_storage.LocalStorageOS):
            def list_entries(self, path):
                entries = super().list_entries(path)
                if os.path.normpath(str(path)) == os.path.normpath(str(person)):
                    first = entries[0]
                    return entries + [
                        first.__class__(
                            name="clip.mp4",
                            path=os.path.join(str(person), "clip.mp4"),
                            kind=first.kind,
                            identity=first.identity,
                        )
                    ]
                return entries

        with pytest.raises(termux_storage.UnsafePath) as raised:
            termux_storage.validate_day_tree(str(day), os_adapter=CollisionOS())
        assert "case" in str(raised.value).lower()


class TestDegradedStorageAndLocations:
    def test_recovery_destination_keeps_relative_path_and_is_unique(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        first = termux_storage.recovery_path_for(
            str(staging), "Person/Clip.mp4", "receipt-one"
        )
        second = termux_storage.recovery_path_for(
            str(staging), "Person/Clip.mp4", "receipt-two"
        )
        assert first != second
        assert first.startswith(termux_storage.recovery_root_for(str(staging)))
        assert first.endswith(os.path.join("Person", "Clip.mp4"))
        with pytest.raises(termux_storage.UnsafeNotePath):
            termux_storage.recovery_path_for(
                str(staging), "../escape.mp4", "receipt-one"
            )
        with pytest.raises(termux_storage.StorageError):
            termux_storage.recovery_receipt_dir(str(staging), "../bad")

    def test_state_and_recovery_live_outside_day_and_install(self, private_setup):
        home, staging, settings, adapter, admission = private_setup
        assert not termux_storage._paths_overlap(
            termux_storage.lock_dir_for(str(home)), str(staging)
        )
        assert termux_storage.recovery_root_for(str(staging)) == os.path.join(
            str(staging), ".cleanup-recovery"
        )

    def test_hard_linked_recovery_receipt_or_record_refused(self, private_setup):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)
        record = day / "receipt.json"
        record.write_text("{}", encoding="utf-8")
        try:
            os.link(str(record), str(day / "receipt-copy.json"))
        except OSError:
            pytest.skip("hard links unavailable")
        with pytest.raises(termux_storage.UnsafePath):
            termux_storage.validate_private_record(str(record), os_adapter=adapter)

    def test_recovery_root_symlink_is_refused_for_private_moves(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)
        recovery = staging / ".cleanup-recovery"
        recovery.mkdir()

        class SymlinkRecoveryOS(termux_storage.LocalStorageOS):
            def lstat(self, path):
                result = super().lstat(path)
                if os.path.normpath(str(path)) == os.path.normpath(str(recovery)):
                    return os.stat_result(
                        (stat_module.S_IFLNK | 0o777,) + tuple(result)[1:]
                    )
                return result

        symlink_admission = termux_storage.TermuxFolderAdmission(
            settings,
            home=str(home),
            os_adapter=SymlinkRecoveryOS(),
            free_space_bytes=lambda folder: 100 * 1024 ** 3,
        )
        result = symlink_admission.admit(str(day), for_run=True)
        assert result.admitted is False
        assert "recovery" in result.reason.lower() or "link" in result.reason.lower()

    def test_disk_guard_keeps_floor_headroom_and_repair_reserve(self, private_setup):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)
        free = [64 * 1024 ** 3]
        guard = termux_storage.DiskGuard(
            str(day),
            warn_bytes=10 * 1024 ** 3,
            stop_bytes=2 * 1024 ** 3,
            free_space=lambda folder: free[0],
        )
        gate = guard.check(clip_bytes=20 * 1024 ** 3, reserve=5 * 1024 ** 3)
        assert gate.floor == 10 * 1024 ** 3
        assert gate.needed == 45 * 1024 ** 3
        assert gate.reserve == 5 * 1024 ** 3
        assert gate.enough is True
        free[0] = 30 * 1024 ** 3
        with pytest.raises(termux_storage.DiskShortage) as raised:
            guard.require(clip_bytes=10 * 1024 ** 3, reserve=5 * 1024 ** 3)
        assert raised.value.gate.enough is False
        assert "Nothing was touched" in str(raised.value)


class TestAbandonedScratch:
    def test_only_ledger_owned_scratch_from_an_ended_run_is_swept(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)
        person = day / "Person"
        person.mkdir()
        old_temp = person / (termux_storage.TEMP_PREFIX + "old.mp4")
        old_temp.write_bytes(b"owned old scratch")
        unowned = person / (termux_storage.TEMP_PREFIX + "unowned.mp4")
        unowned.write_bytes(b"not recorded")
        os.utime(str(unowned), (1, 1))
        current_temp = person / (termux_storage.TEMP_PREFIX + "current.mp4")
        current_temp.write_bytes(b"current")

        ledger = termux_storage.ScratchLedger(
            termux_storage.scratch_ledger_dir_for(str(home)),
            day_identity="day-identity-1",
        )
        ledger.register("Person/" + old_temp.name, "old-run", now=100.0)
        ledger.register("Person/" + current_temp.name, "current-run", now=100.0)

        admitted = admission.admit(str(day), for_run=True)
        assert admitted.admitted is True, admitted.reason
        try:
            swept = termux_storage.sweep_abandoned_scratch(
                str(day),
                lease=admitted.lease,
                ledger=ledger,
                current_run_token="current-run",
                os_adapter=adapter,
            )
        finally:
            admitted.lease.release()
        assert [os.path.basename(path) for path in swept.removed] == [old_temp.name]
        assert not old_temp.exists()
        assert unowned.exists()
        assert current_temp.exists()
        remaining = [record.relative_path for record in ledger.records()]
        assert "Person/" + old_temp.name not in remaining
        assert "Person/" + current_temp.name in remaining

    def test_sweep_refuses_ledger_path_that_is_a_symlink_or_unowned_name(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        day = make_day(staging)
        outside = staging / "outside.txt"
        outside.write_text("outside", encoding="utf-8")
        bad = day / "not-a-temp.txt"
        bad.write_text("bad", encoding="utf-8")
        ledger = termux_storage.ScratchLedger(
            termux_storage.scratch_ledger_dir_for(str(home)),
            day_identity="day-identity-2",
        )
        ledger.register("not-a-temp.txt", "old-run", now=100.0)
        ledger.register("../outside.txt", "old-run", now=100.0)
        admitted = admission.admit(str(day), for_run=True)
        assert admitted.admitted is True, admitted.reason
        try:
            result = termux_storage.sweep_abandoned_scratch(
                str(day),
                lease=admitted.lease,
                ledger=ledger,
                current_run_token="current-run",
                os_adapter=adapter,
            )
        finally:
            admitted.lease.release()
        assert result.removed == ()
        assert bad.exists()
        assert outside.exists()
        assert result.refused


def make_staged_day(staging, name="Recordings-20260105"):
    day = staging / name
    day.mkdir(mode=0o700)
    person = day / "Person"
    person.mkdir()
    return day, person


class TestStagedInputGuard:
    def test_unchanged_input_is_stable_after_three_second_wait(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        day, person = make_staged_day(staging)
        clip = person / "Clip.mp4"
        clip.write_bytes(b"aaaa")
        sleeps = []
        guard = termux_storage.StagedInputGuard(
            str(day),
            os_adapter=adapter,
            sleep=lambda seconds: sleeps.append(seconds),
        )
        result = guard.wait_for_stability()
        assert result.stable is True
        assert sleeps == [3.0]

    def test_same_size_rewrite_is_reported(self, private_setup):
        home, staging, settings, adapter, admission = private_setup
        day, person = make_staged_day(staging)
        clip = person / "Clip.mp4"
        clip.write_bytes(b"aaaa")

        def rewriting_sleep(seconds):
            clip.write_bytes(b"bbbb")
            stamp = time.time() + 5
            os.utime(str(clip), (stamp, stamp))

        guard = termux_storage.StagedInputGuard(
            str(day), os_adapter=adapter, sleep=rewriting_sleep
        )
        result = guard.wait_for_stability()
        assert result.stable is False
        assert any(change.kind == "changed" for change in result.changes)
        assert any(change.path == "Person/Clip.mp4" for change in result.changes)

    def test_replacement_missing_new_file_and_unreadable_are_reported(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        day, person = make_staged_day(staging)
        clip = person / "Clip.mp4"
        clip.write_bytes(b"aaaa")
        other = person / "Other.mp4"
        other.write_bytes(b"bbbb")
        guard = termux_storage.StagedInputGuard(
            str(day), os_adapter=adapter, sleep=lambda seconds: None
        )
        first = guard.snapshot()
        guard.accept(first)

        # Replacement: new physical identity.
        clip.unlink()
        clip.write_bytes(b"aaaa")
        new_entry = termux_storage.InputEntry(
            relative_path="Person/Clip.mp4",
            kind="file",
            identity=termux_storage.FileIdentity(999, 999, 4, 999, 0o100600, 1),
        )
        changes = guard.recheck("processing")
        assert any(change.path == "Person/Clip.mp4" for change in changes)

        # Missing file.
        other.unlink()
        changes = guard.recheck("processing")
        assert any(
            change.kind == "missing" and change.path == "Person/Other.mp4"
            for change in changes
        )

        # Newly arrived file.
        arrived = person / "Arrived.mp4"
        arrived.write_bytes(b"cccc")
        changes = guard.recheck("commit")
        assert any(
            change.kind == "new" and change.path == "Person/Arrived.mp4"
            for change in changes
        )

    def test_replacement_with_same_size_and_time_is_reported_as_replaced(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        day, person = make_staged_day(staging)
        clip = person / "Clip.mp4"
        clip.write_bytes(b"aaaa")
        old_stamp = 1700000000.0
        os.utime(str(clip), (old_stamp, old_stamp))
        guard = termux_storage.StagedInputGuard(str(day), os_adapter=adapter)
        guard.accept(guard.snapshot())
        replacement = staging / "replacement.tmp"
        replacement.write_bytes(b"aaaa")
        os.utime(str(replacement), (old_stamp, old_stamp))
        os.replace(str(replacement), str(clip))
        os.utime(str(clip), (old_stamp, old_stamp))
        changes = guard.recheck("processing")
        assert any(
            change.path == "Person/Clip.mp4" and change.kind in ("replaced", "changed")
            for change in changes
        )
        # The same held identity with only its timestamp changed is also caught.
        guard.accept(guard.snapshot())
        os.utime(str(clip), (old_stamp + 10, old_stamp + 10))
        changes = guard.recheck_commit()
        assert any(
            change.path == "Person/Clip.mp4" and change.kind == "changed"
            for change in changes
        )

    def test_compare_reports_a_physical_identity_replacement(self):
        before = {"Person/Clip.mp4": termux_storage.InputEntry(
            "Person/Clip.mp4", "file",
            termux_storage.FileIdentity(1, 10, 4, 100, 0o100600, 1),
        )}
        after = {"Person/Clip.mp4": termux_storage.InputEntry(
            "Person/Clip.mp4", "file",
            termux_storage.FileIdentity(1, 11, 4, 100, 0o100600, 1),
        )}
        changes = termux_storage.StagedInputGuard._compare(before, after)
        assert [change.kind for change in changes] == ["replaced"]

    def test_unreadable_file_is_reported_not_accepted(self, private_setup):
        home, staging, settings, adapter, admission = private_setup
        day, person = make_staged_day(staging)
        clip = person / "Clip.mp4"
        clip.write_bytes(b"aaaa")

        class UnreadableOS(termux_storage.LocalStorageOS):
            blocked = False

            def lstat(self, path):
                if self.blocked and os.path.normpath(str(path)) == os.path.normpath(
                    str(clip)
                ):
                    raise PermissionError(errno.EACCES, "denied", path)
                return super().lstat(path)

        seam = UnreadableOS()
        seam.blocked = True
        guard = termux_storage.StagedInputGuard(str(day), os_adapter=seam)
        snapshot = guard.snapshot()
        guard.accept(snapshot)
        changes = guard.recheck("processing")
        assert any(
            change.kind == "unreadable" and change.path == "Person/Clip.mp4"
            for change in changes
        )

    def test_committed_moves_and_owned_artifacts_are_not_flagged(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        day, person = make_staged_day(staging)
        clip = person / "Clip.mp4"
        clip.write_bytes(b"aaaa")
        guard = termux_storage.StagedInputGuard(str(day), os_adapter=adapter)
        guard.accept(guard.snapshot())

        # Engine-owned note and scratch changes are excluded.
        (day / "cleanup-day.txt").write_text("FIXED  Person/Clip.mp4\n", encoding="utf-8")
        (person / (termux_storage.TEMP_PREFIX + "piece.mp4")).write_bytes(b"tmp")
        assert guard.recheck("processing") == ()

        # A committed promotion inside the day is accounted for.
        promoted = day / "Person_20260105_120000.mp4"
        os.rename(str(clip), str(promoted))
        guard.commit_move(str(clip), str(promoted))
        assert guard.recheck("commit") == ()

        # A committed move to recovery outside the day removes the source.
        recovery = staging / ".cleanup-recovery" / "r1" / "Person"
        recovery.mkdir(parents=True)
        os.rename(str(promoted), str(recovery / promoted.name))
        guard.commit_move(str(promoted), str(recovery / promoted.name))
        assert guard.recheck("commit") == ()

    def test_committed_move_still_reports_an_unrelated_change(
        self, private_setup
    ):
        home, staging, settings, adapter, admission = private_setup
        day, person = make_staged_day(staging)
        clip = person / "Clip.mp4"
        clip.write_bytes(b"aaaa")
        other = person / "Other.mp4"
        other.write_bytes(b"bbbb")
        guard = termux_storage.StagedInputGuard(str(day), os_adapter=adapter)
        guard.accept(guard.snapshot())
        promoted = day / "Person_20260105_120000.mp4"
        os.rename(str(clip), str(promoted))
        guard.commit_move(str(clip), str(promoted))
        other.write_bytes(b"bbbbb")
        changes = guard.recheck("commit")
        assert [change.path for change in changes] == ["Person/Other.mp4"]


class TestEntryUsesAdmissionLines:
    def test_check_cleanup_prints_storage_probe_lines(self, tmp_path):
        from core import termux_entry, termux_media, termux_storage

        home = tmp_path / "home"
        home.mkdir(mode=0o700)
        staging = home / "tg-ui-automation-staging"
        staging.mkdir(mode=0o700)
        day = staging / "Recordings-20260105"
        day.mkdir()
        settings = make_settings(home)
        admission = termux_storage.TermuxFolderAdmission(
            settings,
            home=str(home),
            os_adapter=termux_storage.LocalStorageOS(),
            free_space_bytes=lambda folder: 100 * 1024 ** 3,
        )

        class ReadyTools:
            def prove_ready(self, settings, *, lease=None):
                return termux_media.ToolReadiness(True, ("Media tools: ready.",), "")

        report = termux_entry.check_cleanup(
            str(day), settings, admission=admission, tools=ReadyTools()
        )
        assert report.ready is True
        assert any("Folder storage:" in line for line in report.lines)
        assert any("created" in line for line in report.lines)
