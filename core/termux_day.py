"""Android wiring between the manual Termux entry and the shared day engine.

This module owns only the Android-specific adapters the engine accepts at its
boundaries: the owned tool runner returning bounded outcomes, the no-replace
storage operations and durability syncs, the keep-Originals disposition
extension, and the repair capability extension.  The day assembly, healing,
naming and note rules stay in ``cleanup_engine``.
"""

import os
from typing import Optional

from . import bounded_capture
from . import cleanup_engine
from . import clip_normalizer
from . import config
from .termux_process import Deadlines
from .termux_repair import repair_for_settings


class TermuxFileOps:
    """No-replace moves and durability operations on the Day Folder filesystem."""

    def __init__(self, os_adapter=None):
        from .termux_storage import LocalStorageOS

        self._os = os_adapter or LocalStorageOS()

    @property
    def adapter(self):
        """Return the storage adapter this boundary delegates to."""
        return self._os

    def identity(self, path: str):
        return self._os.entry_identity(path)

    def path_exists(self, path: str) -> bool:
        return self._os.path_exists(path)

    def rename_noreplace(self, source: str, destination: str) -> None:
        self._os.rename_noreplace(source, destination)

    def sync_dir(self, path: str) -> None:
        self._os.sync_dir(path)

    def sync_file(self, path: str) -> None:
        self._os.sync_file(path)


class TermuxEngineRunner:
    """Run one engine command through the owned runner and return its outcome."""

    def __init__(self, tools, lease, *, long_deadline_seconds: Optional[float] = None):
        self._tools = tools
        self._lease = lease
        self._long_deadline = (
            Deadlines().long_job_seconds
            if long_deadline_seconds is None
            else float(long_deadline_seconds)
        )

    def _deadline(self, command) -> float:
        # Every command the engine sends here without the progress watchdog
        # reads a real recording (decode, frame count, tolerant read, header or
        # packet probe). None of them is the short synthetic proof job, so all
        # get the long bounded job deadline instead of the short-probe limit.
        return self._long_deadline

    def __call__(self, command, *, watch_progress: bool = False):
        from .termux_toolchain import validate_media_command

        validate_media_command(
            command,
            allowed_concat_root=getattr(self._lease, "folder", None),
        )
        reducer = cleanup_engine.reducer_for_command(command)
        deadline = None if watch_progress else self._deadline(command)
        dump = getattr(self._tools, "dump", None)
        if dump is not None:
            dump(command)
        result = self._tools.run(
            command,
            lease=self._lease,
            deadline_seconds=deadline,
            watch_progress=watch_progress,
            reducer=reducer,
        )
        problem = str(getattr(result, "problem", "") or "")
        if problem:
            diagnostic = str(getattr(result, "output", "") or "")
            reason = f"{problem}: {diagnostic}" if diagnostic else problem
            raise cleanup_engine.MachineToolFault(reason)
        diagnostic = str(getattr(result, "output", "") or "")
        return bounded_capture.CapturedOutcome(
            return_code=int(result.return_code),
            feed_complete=bool(getattr(result, "feed_complete", True)),
            diagnostic=diagnostic,
            diagnostic_truncated=bool(
                getattr(result, "diagnostic_truncated", False)
            ),
            read_error=str(getattr(result, "read_error", "") or ""),
            facts=getattr(result, "facts", None),
            stats=getattr(result, "stats", None),
        )


class _OwnedScratch:
    """Ledger and safe sweep for scratch owned by one Android day run."""

    def __init__(self, ledger, lease, os_adapter=None):
        self._ledger = ledger
        self._lease = lease
        self._os = os_adapter

    def register(self, relative_path, run_token, *, now):
        self._ledger.register(relative_path, run_token, now=now)

    def forget(self, relative_path):
        self._ledger.forget(relative_path)

    def sweep(self, day_folder, current_run_token):
        from . import termux_recovery
        from . import termux_storage

        protected = ()
        staging_root = getattr(self._lease, "staging_root", None)
        if staging_root:
            receipts = termux_recovery.day_receipts(
                staging_root, day_folder, os_adapter=self._os
            )
            protected = tuple(
                receipt.temporary_relative for receipt in receipts
            )
        return termux_storage.sweep_abandoned_scratch(
            day_folder,
            lease=self._lease,
            ledger=self._ledger,
            current_run_token=current_run_token,
            os_adapter=self._os,
            protected_paths=protected,
        )


class KeepOriginalsDisposition(cleanup_engine.DayDisposition):
    """Explicit Android keep mode: verify the day, leave everything else in place."""

    originals_mode = config.ORIGINALS_KEEP
    readiness_line = (
        "Originals: will stay in place on purpose because the cleanup is set "
        "to keep them."
    )

    def __init__(self):
        self.messages_seen = []

    def after_publish(self, context):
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


def build_day_cleanup(
    folder: str,
    settings,
    toolchain,
    tools,
    lease,
    *,
    input_guard,
    os_adapter=None,
    repair=None,
    disposition=None,
    sleep=None,
    clock=None,
):
    """Build the shared engine with every Android boundary adapter attached."""
    from .termux_toolchain import AndroidMedia

    media = AndroidMedia(toolchain, tools, lease=lease)
    file_ops = TermuxFileOps(os_adapter)
    runner = TermuxEngineRunner(tools, lease)
    owned_scratch = None
    home = getattr(lease, "home", None)
    identity = getattr(lease, "identity_key", None)
    if home and identity:
        from . import termux_storage

        ledger = termux_storage.ScratchLedger(
            termux_storage.scratch_ledger_dir_for(home),
            day_identity=identity,
        )
        owned_scratch = _OwnedScratch(ledger, lease, file_ops.adapter)
    if repair is None:
        repair = repair_for_settings(
            settings,
            tools=tools,
            lease=lease,
            video_tool=toolchain.ffmpeg_path,
        )
    if disposition is None:
        from .termux_recovery import RecoveryDisposition

        disposition = RecoveryDisposition(
            folder,
            getattr(lease, "staging_root", settings.staging_root),
            originals_mode=getattr(settings, "originals", config.ORIGINALS_MOVE),
            leftover_originals=getattr(
                settings,
                "leftover_originals",
                cleanup_engine.LEFTOVER_ORIGINALS_FINISH,
            ),
            os_adapter=file_ops.adapter,
        )
    capability = clip_normalizer.ToolCapability(
        ready=True,
        identity=f"FFmpeg {toolchain.version}",
        encoder=media.pinned_encoder(),
        reason=(
            f"FFmpeg at '{toolchain.ffmpeg_path}' and FFprobe at "
            f"'{toolchain.ffprobe_path}' already passed the Android toolchain "
            "proof with software H.264 and AAC."
        ),
    )
    kwargs = dict(
        tool_path=toolchain.ffmpeg_path,
        untrunc_path=getattr(settings, "untrunc_path", None),
        runner=runner,
        watch_runner=lambda command: runner(command, watch_progress=True),
        shape_reader=media.shape_reader,
        sound_reader=media.sound_reader,
        encoder_chooser=media.pinned_encoder,
        capability_probe=lambda: capability,
        disk_warn_bytes=settings.disk_warn_bytes,
        disk_stop_bytes=settings.disk_stop_bytes,
        empty_clips=settings.empty_clips,
        pictureless_day_file=settings.pictureless_day_file,
        thin_days=settings.thin_days,
        stray_day_file=settings.stray_day_file,
        leftover_originals=settings.leftover_originals,
        gate=None,
        media=media,
        input_guard=input_guard,
        disposition=disposition,
        repair=repair,
        file_ops=file_ops,
        strict_prior_results=True,
        staging_root=getattr(lease, "staging_root", settings.staging_root),
        free_space_bytes=file_ops.adapter.disk_free,
        scratch_ledger=owned_scratch,
        scratch_sweeper=(owned_scratch.sweep if owned_scratch is not None else None),
    )
    if sleep is not None:
        kwargs["sleep"] = sleep
    if clock is not None:
        kwargs["clock"] = clock
    return cleanup_engine.DayCleanup(folder, **kwargs)
