"""Small shared helpers for staged-group publication.

Hardware-only and ultra-parallel processing both hand a staged day file to the
same guarded promotion publisher.  Keeping the record/message/day-look and
hold-wording helpers here stops the two publication paths from drifting apart.
"""

from __future__ import annotations

from typing import Optional, Sequence

from . import promotion_record, recording_exclusion


def apply_records(engine, records) -> None:
    from .cleanup_engine import NOTE_COMPLETE, NOTE_SUMMARY, NoteRecord

    if engine._note is None:
        return
    for record in records:
        if record.kind in (NOTE_SUMMARY, NOTE_COMPLETE):
            continue
        engine._note.append_once(
            NoteRecord(kind=record.kind, path=record.path, detail=record.detail)
        )


def apply_messages(engine, messages: Sequence[str]) -> None:
    for message in messages:
        if message not in engine._run_messages:
            engine._run_messages.append(message)


def apply_day_look(engine, person: str, look) -> None:
    if look is not None and person not in engine._day_looks:
        engine._day_looks[person] = look


def recording_hold_reason(error: Exception) -> str:
    if isinstance(error, recording_exclusion.RecordingInputBusy):
        return (
            "publishing a day file was deferred because an input Clip is still "
            "open for writing or cannot be protected against a writer; every "
            "Original stays where it lies"
        )
    if isinstance(error, recording_exclusion.RecordingExclusionBusy):
        return (
            "publishing a day file was deferred because a recorder is starting "
            "or still writing a protected folder; every Original stays where "
            "it lies"
        )
    return (
        "publishing a day file was deferred because recording safety could not "
        f"be verified ({error}); every Original stays where it lies"
    )


def record_still_in_ledger(day_folder: str, token: Optional[str]) -> bool:
    if not token:
        return False
    records, problem = promotion_record.read_promotion_ledger(day_folder)
    if records is None:
        return True
    return any(record.token == token for record in records)
