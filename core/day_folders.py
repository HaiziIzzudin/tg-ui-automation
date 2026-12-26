"""The one answer to "where does a Clip's Day Folder live?".

A recording lands in a Day Folder named for its Recording Day, and a Listed
Person's own folder sits directly inside that. Three programs need the same
answer: the recorder that writes a Clip, the Daily Cleanup that tidies one day,
and the one-off move that puts old recordings into the new layout. The shape
therefore lives here once, so no caller can spell it differently.

This module is pure: strings in, strings out. It never looks at a disk, a
clock, or a Schedule, and it never creates anything. The Recording Day arrives
already decided by the caller, because only the caller holds the Schedule.
"""

import datetime
import os

# The date part of a Day Folder's name, and of a Clip's name. Four digits, so
# a Clip from 2024 can never be filed under 1924.
DAY_FOLDER_DATE_FORMAT = "%Y%m%d"

# Bookkeeping files a cleanup must recognise at the top of a Day Folder on
# every platform, including the cleanup-only Android bundle.
RECOVERY_LEDGER_NAME = "cleanup-recovery.json"
PROMOTION_LEDGER_NAME = "cleanup-promotion.json"
IDENTITY_CSV_NAME = "recording-identity.csv"


def day_folder_name(folder_prefix: str, recording_day: datetime.date) -> str:
    """Return the Day Folder's name: the prefix, one dash, and the date.

    An empty prefix is a real setting, not a mistake: the name is then just the
    eight-digit date, with no leading dash. Surrounding spaces on the prefix are
    not part of a folder name, so they are trimmed first.
    """
    date_text = recording_day.strftime(DAY_FOLDER_DATE_FORMAT)
    prefix = (folder_prefix or "").strip()
    if not prefix:
        return date_text
    return f"{prefix}-{date_text}"


def day_folder_path(
    save_folder: str, folder_prefix: str, recording_day: datetime.date
) -> str:
    """Return the Day Folder of *recording_day* inside *save_folder*."""
    return os.path.join(save_folder, day_folder_name(folder_prefix, recording_day))


def recording_day_from_folder_name(folder_name: str):
    """Return the Recording Day a Day Folder's name carries, or ``None``.

    The name is the prefix, one dash, and eight digits, or the eight digits
    alone when there is no prefix. The date must be a real calendar date: a
    folder called ``Clips-20241301`` is not a Day Folder, and guessing a nearby
    day would be worse than refusing.
    """
    text = (folder_name or "").strip()
    date_text_length = len(datetime.date(2000, 1, 1).strftime(
        DAY_FOLDER_DATE_FORMAT
    ))
    if len(text) < date_text_length or not text[-date_text_length:].isdigit():
        return None
    if len(text) > date_text_length and text[-date_text_length - 1] != "-":
        return None
    try:
        return datetime.datetime.strptime(
            text[-date_text_length:], DAY_FOLDER_DATE_FORMAT
        ).date()
    except ValueError:
        return None


def person_folder_path(day_folder: str, clean_name: str) -> str:
    """Return one Listed Person's folder, directly inside *day_folder*.

    There is no grouping folder between the two: a person's Clips sit one level
    below the Day Folder and no deeper.
    """
    return os.path.join(day_folder, clean_name)


def clip_folder_path(
    save_folder: str,
    folder_prefix: str,
    recording_day: datetime.date,
    clean_name: str = "",
) -> str:
    """Return the folder a Clip is written into.

    A Listed Person's Clip goes into that person's own folder inside the Day
    Folder. A screen Clip or a nameless Clip goes at the Day Folder's top level,
    which is what an empty *clean_name* asks for.
    """
    day_folder = day_folder_path(save_folder, folder_prefix, recording_day)
    if clean_name:
        return person_folder_path(day_folder, clean_name)
    return day_folder
