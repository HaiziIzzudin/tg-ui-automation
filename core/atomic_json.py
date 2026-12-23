"""One private same-directory atomic JSON writer shared by the programs.

Every caller needs the same shape: write the complete JSON bytes into a new
private temporary file beside the destination, sync it, then replace the
destination in one step. A failed write removes only the temporary file, so a
previous complete document is never truncated or replaced by half a file.
"""

import json
import os
import tempfile
import uuid


def atomic_write_json(
    path: str,
    payload: dict,
    *,
    durable: bool = True,
    sort_keys: bool = True,
    temp_prefix: str = ".tmp-",
    temp_suffix: str = ".json",
    use_mkstemp: bool = False,
    ignore_fsync_error: bool = False,
) -> None:
    """Write *payload* as UTF-8 JSON through a same-directory replacement.

    The parent folder is created when missing, the temporary file is private
    (0600), and the final replacement uses ``os.replace`` only after the write
    (and, when *durable* is true, the file sync) has finished.
    """
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    data = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=sort_keys,
        separators=(",", ":"),
    ).encode("utf-8")

    if use_mkstemp:
        file_descriptor, temporary = tempfile.mkstemp(
            prefix=temp_prefix, suffix=temp_suffix, dir=directory
        )
    else:
        temporary = os.path.join(
            directory, f"{temp_prefix}{uuid.uuid4().hex}{temp_suffix}"
        )
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        file_descriptor = os.open(temporary, flags, 0o600)

    try:
        try:
            with os.fdopen(file_descriptor, "wb") as handle:
                handle.write(data)
                if durable or ignore_fsync_error:
                    handle.flush()
                    try:
                        os.fsync(handle.fileno())
                    except OSError:
                        if not ignore_fsync_error:
                            raise
        except BaseException:
            if not use_mkstemp:
                # fdopen closes the descriptor on failure; only the path stays.
                pass
            raise
        os.replace(temporary, path)
    finally:
        if os.path.lexists(temporary):
            try:
                os.unlink(temporary)
            except OSError:
                pass
