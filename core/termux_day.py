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
from .termux_repair import repair_for_settings


class TermuxFileOps:
    """No-replace moves and durability operations on the Day Folder filesystem."""

    def __init__(self, os_adapter=None):
        from .termux_storage import LocalStorageOS

        self._os = os_adapter or LocalStorageOS()

    def identity(self, path: str):
        return self._os.entry_identity(path)

    def path_exists(self, path: str) -> bool:
        return self._os.path_exists(path)

    def rename_noreplace(self, source: str, destination: str) -> None:
        self._os.rename_noreplace(source, destination)

    def sync_dir(self, path: str) -> None:
        self._os.sync_dir(path)

    def sync_file(self, path: str) -> None:
        flags = os.O_RDWR if os.name == "nt" else os.O_RDONLY
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(path, flags)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class TermuxEngineRunner:
    """Run one engine command through the owned runner and return its outcome."""

    def __init__(self, tools, lease, *, long_deadline_seconds: float = 600.0):
        self._tools = tools
        self._lease = lease
        self._long_deadline = long_deadline_seconds

    def _deadline(self, command) -> Optional[float]:
        text = [str(part) for part in command]
        if any(part in text for part in ("-show_entries",)):
            return self._long_deadline
        if text and os.path.basename(text[0]).casefold().startswith("ffprobe"):
            return self._long_deadline
        return None

    def __call__(self, command, *, watch_progress: bool = False):
        reducer = cleanup_engine.reducer_for_command(command)
        deadline = None if watch_progress else self._deadline(command)
        dump = getattr(self._tools, "dump", None)
        if dump is not None:
            dump(command)
        try:
            result = self._tools.run(
                command,
                lease=self._lease,
                deadline_seconds=deadline,
                watch_progress=watch_progress,
                reducer=reducer,
            )
        except TypeError as error:
            if "reducer" not in str(error):
                raise
            result = self._tools.run(
                command,
                lease=self._lease,
                deadline_seconds=deadline,
                watch_progress=watch_progress,
            )
        diagnostic = result.output or ""
        if result.problem:
            diagnostic = (
                f"{result.problem}: {diagnostic}" if diagnostic else result.problem
            )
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


class KeepOriginalsDisposition(cleanup_engine.DayDisposition):
    """Explicit Android keep mode: verify the day, leave everything else in place."""

    originals_mode = "keep"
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
            originals_mode=getattr(settings, "originals", "move-to-recovery"),
            leftover_originals=getattr(
                settings,
                "leftover_originals",
                cleanup_engine.LEFTOVER_ORIGINALS_FINISH,
            ),
            os_adapter=file_ops._os,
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
        free_space_bytes=file_ops._os.disk_free,
    )
    if sleep is not None:
        kwargs["sleep"] = sleep
    if clock is not None:
        kwargs["clock"] = clock
    return cleanup_engine.DayCleanup(folder, **kwargs)
