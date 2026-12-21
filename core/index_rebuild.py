"""The index-rebuild program: where it lives, and whether it can do its job.

A family-A Clip — one whose mp4 index was never written — is repaired by
rebuilding that index against any healthy Clip recorded by the same recorder.
The program that does it (`untrunc`) ships inside this repository, under
`tools/untrunc/` beside the programs, with its licence text, a `SOURCE.txt`
recording the release address and a fingerprint of every file, and a small test
pair: a two-second healthy recording and a copy with its index cut off. Nothing
is fetched, installed or unpacked on the operator's machine, so cloning the
repository delivers a working rung.

**How it is found.** From the running program's own folder, never the working
directory. The default is `tools/untrunc/untrunc.exe`; the setting
`STREAMS_UNTRUNC_PATH` overrides it in the `STREAMS_FFMPEG_PATH` style — a bare
name is looked up on the system path, a full path is used as given, and an empty
or absent value means the default, never "off". There is no switch for this rung:
a switch would create a machine that runs with a silently missing repair.

**How it proves itself.** Two questions, answered by a real short job and never by
a version number: can the program be started at all, and can it rebuild the
shipped test pair. The rebuilt file must open, decode with zero decode failures,
and report a length within one second of the healthy test recording's. The check
writes only in the system temporary folder and removes its output, so it can run
before anything in a Day Folder is written or renamed.

**No version is compared anywhere.** The shipped build is pinned by identity (the
fingerprints in `SOURCE.txt`) and proves itself by rebuilding the pair. A
mismatched build therefore shows up as a failed rung at R4, never as a refused
Clip and never as a startup guess.
"""

import os
import shutil
import tempfile
from dataclasses import dataclass
from typing import Callable, Optional

from . import clip_normalizer
from .paths import PROJECT_ROOT

# The folder that ships beside the programs, and the program inside it.
TOOL_FOLDER_NAME = "untrunc"
PROGRAM_NAME = "untrunc.exe"

# The files the folder ships, by the names a reader will look for.
TEST_REFERENCE_NAME = "test-reference.mp4"
TEST_BROKEN_NAME = "test-broken.mp4"
LICENCE_NAME = "LICENCE.txt"
SOURCE_NAME = "SOURCE.txt"

# What the check writes: its own name, inside the temporary folder it makes.
REBUILT_TEST_NAME = "rebuilt-" + TEST_BROKEN_NAME
WORK_FOLDER_PREFIX = "index-rebuild-check-"

# The rebuilt file's own picture timeline must sit this close to the reference's.
# One second, because both files are short recordings of the same two seconds and
# an index rebuild must not change how much was recorded.
LENGTH_TOLERANCE_SECONDS = 1.0

# The three sentences a person reads. The first is the whole readiness answer; the
# other two name the path and the setting, because that line is the one an
# operator acts on.
READY_SENTENCE = (
    "Index rebuild tool: ready. It rebuilt a test Clip from its test reference."
)
NOT_FOUND_SENTENCE = (
    "Index rebuild tool: not ready. The program was not found at '{path}'. Set "
    "STREAMS_UNTRUNC_PATH to its location, then check again."
)
CANNOT_REBUILD_SENTENCE = (
    "Index rebuild tool: not ready. The program could not rebuild a test Clip. "
    "Set STREAMS_UNTRUNC_PATH to a working build, then check again."
)

# The one command-line flag an unattended run needs: without it the program waits
# for a key after it finishes, which would hang the check and the ladder alike.
QUIET_FLAG = "-n"
DESTINATION_FLAG = "-dst"


@dataclass(frozen=True)
class ToolCheck:
    """One answer to "can the index-rebuild program do its job on this machine?".

    ``found`` says whether the configured path exists at all, ``path`` is what was
    looked for (so the not-found sentence can name it), and ``sentence`` is the
    whole line the readiness report prints. ``ready`` is True only when the
    program really rebuilt the shipped pair into a file that opens, decodes
    cleanly and holds the reference's own length.
    """

    ready: bool
    found: bool
    path: str
    sentence: str

    def line(self) -> str:
        """Return the one line the readiness report carries."""
        return self.sentence


@dataclass(frozen=True)
class RebuildAttempt:
    """What one rebuild did: did the program start, and did it write a file?

    The difference between the two is the whole third outcome of R4. ``started``
    is False only when the program could not be run at all — it is gone, or its
    bytes no longer make a program — which is a machine fault that must stop that
    person's day rather than mark anything done. ``wrote`` False with ``started``
    True is a failed rung: it ran and produced nothing usable, so the ladder
    carries on to the cut.
    """

    started: bool
    wrote: bool
    feed_complete: bool = True


def program_folder() -> str:
    """Return the folder the programs live in, never the working directory."""
    return PROJECT_ROOT


def tool_folder() -> str:
    """Return the folder the bundled rebuild program ships in."""
    return os.path.join(program_folder(), "tools", TOOL_FOLDER_NAME)


def default_tool_path() -> str:
    """Return the default program path: beside the programs, never the cwd."""
    return os.path.join(tool_folder(), PROGRAM_NAME)


def resolve_tool_path(value: Optional[str]) -> str:
    """Return the program path *value* names, or the default.

    A bare name stays a bare name (it is looked up on the system path when the
    program is found), a full path is used as given, and an empty or absent value
    means the default. There is no spelling that means "off".
    """
    text = (value or "").strip()
    if not text:
        return default_tool_path()
    return text


def find_tool(
    path: Optional[str] = None, which: Optional[Callable] = None
) -> Optional[str]:
    """Return the program's real location, or ``None`` when it is not there.

    A bare name goes through the system path lookup, which is what makes
    ``STREAMS_UNTRUNC_PATH=untrunc.exe`` mean "wherever this machine keeps it".
    Anything with a folder in it is looked for exactly where it says.
    """
    resolved = resolve_tool_path(path)
    if _is_bare_name(resolved):
        lookup = which or shutil.which
        return lookup(resolved)
    return resolved if os.path.isfile(resolved) else None


def build_rebuild_command(
    tool_path: str, reference_path: str, broken_path: str, output_path: str
) -> list:
    """Return the command that rebuilds *broken_path* against *reference_path*.

    ``-dst`` names the output exactly, so the check and the ladder both know the
    one file they may read and must remove: the program's own default name would
    land the result beside the original with a suffix of its choosing.
    """
    return [
        tool_path,
        QUIET_FLAG,
        DESTINATION_FLAG,
        output_path,
        reference_path,
        broken_path,
    ]


def _default_bounded_runner():
    """Return the Cleanup bounded runner for the default process boundaries.

    The import is local because the engine imports this module at load time. A
    test can still pass its own *runner*; only the omitted-runner default is
    pinned to bounded capture, so no Cleanup path can silently select full text.
    """
    from . import cleanup_engine

    return cleanup_engine.run_bounded_cleanup_command


def check_test_pair(
    tool_path: Optional[str] = None,
    *,
    runner: Optional[Callable] = None,
    video_tool: Optional[str] = None,
    work_dir: Optional[str] = None,
) -> ToolCheck:
    """Ask the program to rebuild the shipped pair, and answer whether it did.

    Two questions by a real short job, never a version number: can it be started
    at all, and does the rebuild come out usable. ``work_dir`` is where the check
    writes (the system temporary folder by default), so a caller can prove that no
    file of its own was touched; the output is removed either way.
    """
    run = runner or _default_bounded_runner()
    video = video_tool or clip_normalizer.DEFAULT_VIDEO_TOOL
    resolved = resolve_tool_path(tool_path)

    found = find_tool(resolved)
    if found is None:
        return ToolCheck(
            ready=False,
            found=False,
            path=resolved,
            sentence=NOT_FOUND_SENTENCE.format(path=resolved),
        )

    folder = work_dir or tempfile.mkdtemp(prefix=WORK_FOLDER_PREFIX)
    makes_its_own_folder = work_dir is None
    output_path = os.path.join(folder, REBUILT_TEST_NAME)
    # Only what this check copied or rebuilt is ever removed: a work folder handed
    # in by a caller belongs to the caller, and emptying it would delete files
    # this check never wrote.
    made: list = []
    try:
        os.makedirs(folder, exist_ok=True)
        # The pair is copied into the temporary folder first, so the check can
        # never write inside the shipped folder: a program that ignored -dst would
        # land its result beside its input.
        reference = _copy_into(folder, TEST_REFERENCE_NAME)
        made.append(reference)
        broken = _copy_into(folder, TEST_BROKEN_NAME)
        made.append(broken)
        made.append(output_path)
        if not _rebuild(found, reference, broken, output_path, run):
            return ToolCheck(
                ready=False,
                found=True,
                path=resolved,
                sentence=CANNOT_REBUILD_SENTENCE,
            )
        if not _rebuilt_is_usable(reference, output_path, video, run):
            return ToolCheck(
                ready=False,
                found=True,
                path=resolved,
                sentence=CANNOT_REBUILD_SENTENCE,
            )
    except OSError:
        return ToolCheck(
            ready=False,
            found=True,
            path=resolved,
            sentence=CANNOT_REBUILD_SENTENCE,
        )
    finally:
        for path in made:
            clip_normalizer.remove_quietly(path)
        if makes_its_own_folder:
            shutil.rmtree(folder, ignore_errors=True)

    return ToolCheck(
        ready=True, found=True, path=resolved, sentence=READY_SENTENCE
    )


def _copy_into(folder: str, name: str) -> str:
    """Copy the shipped *name* into *folder* and return the copy's path."""
    source = os.path.join(tool_folder(), name)
    destination = os.path.join(folder, name)
    shutil.copyfile(source, destination)
    return destination


def _rebuild(
    tool_path: str, reference_path: str, broken_path: str, output_path: str, run: Callable
) -> bool:
    """Run the one real rebuild of the shipped pair and say whether it wrote."""
    return rebuild(
        reference_path,
        broken_path,
        output_path,
        tool_path=tool_path,
        runner=run,
    ).wrote


def _rebuilt_is_usable(
    reference_path: str, output_path: str, video_tool: str, run: Callable
) -> bool:
    """Decode the rebuilt file and prove it is the reference's own recording.

    The reference is measured the same way, because the question is not "is this
    file long" but "did this build rebuild the same recording". Three statements
    have to hold: it holds pictures, it decoded with no failure the detector
    could see, and its picture timeline sits within one second of the reference's.
    """
    from . import cleanup_checks
    from . import cleanup_engine

    try:
        rebuilt = cleanup_checks.measure_file(video_tool, output_path, run)
        original = cleanup_checks.measure_file(video_tool, reference_path, run)
    except (cleanup_engine.ClipUnreadable, OSError):
        # An unreadable or unavailable feed cannot prove the rebuilt pair
        # usable; the availability answer is simply "not ready". A silent tool
        # (ToolWentSilent) or a programming error is a machine fault and still
        # travels up untouched.
        return False
    if rebuilt is None or original is None:
        return False
    if rebuilt.pictures <= 0 or rebuilt.damaged:
        return False
    gap = abs(rebuilt.recording_seconds - original.recording_seconds)
    return gap <= LENGTH_TOLERANCE_SECONDS


def rebuild(
    reference_path: str,
    broken_path: str,
    output_path: str,
    *,
    tool_path: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> RebuildAttempt:
    """Rebuild *broken_path*'s index against *reference_path*, at *output_path*.

    This is the ladder's one call into the program. It answers two things and no
    more: whether the program could be started at all, and whether it left a file
    behind. Whether that file is usable is the ladder's own check, made against
    the Clip's own span — a rebuild that writes a rotten map must be a failed
    rung, never a refusal.

    ``output_path`` is named by the caller so the one file this may read and must
    remove is known: the program's own default name would land the result beside
    the Original under a suffix of its choosing.
    """
    run = runner or _default_bounded_runner()
    resolved = resolve_tool_path(tool_path)
    found = find_tool(resolved)
    if found is None:
        return RebuildAttempt(started=False, wrote=False)

    command = build_rebuild_command(
        found, reference_path, broken_path, output_path
    )
    try:
        outcome = run(command)
    except OSError:
        # The bytes are not a program any more: antivirus, a half-finished copy,
        # or an operator who moved the folder. That is a machine fault, and it is
        # told apart from "it ran and produced nothing" on purpose.
        return RebuildAttempt(started=False, wrote=False)
    # The output is status-only and the exit code is deliberately left to the
    # ladder's independent decode proof. A broken feed is not positive evidence:
    # a file it happened to leave is not called written, so the rung never
    # admits it on an unfinished read.
    feed_complete = bool(getattr(outcome, "feed_complete", True))
    return RebuildAttempt(
        started=True,
        wrote=feed_complete and clip_normalizer.has_content(output_path),
        feed_complete=feed_complete,
    )


def _is_bare_name(path: str) -> bool:
    """True when *path* is a name to look up, not a location to open."""
    if not path:
        return False
    if os.path.isabs(path):
        return False
    for separator in ("/", os.sep, ":"):
        if separator and separator in path:
            return False
    return True
