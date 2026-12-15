"""The one answer to "should the automator hand a day to the cleanup now?".

The Daily Cleanup runs once per Recording Day, at the moment that day's
recording is over:

* under Follow-schedule, when the clock leaves the day's last Time Range;
* under Long-living, and with no Schedule file, when the clock reaches the
  cleanup setting (04:00 by default).

This module is the pure arithmetic of that decision. It never reads a clock, a
disk, a Schedule file, or a process: the caller supplies the moment, the
Schedule it currently holds, the Recording Mode, and the configured clock time.
The caller also owns everything the answer turns into - checking the Day
Folder exists and starting the cleanup child - because those touch the machine.

Two rules keep one automatic run to exactly one day:

* a Recording Day is answered at most once per automator run, so a second
  look at the same day hands nothing over;
* the cleanup time only fires when the clock *crosses* it while the automator
  is running. A run started at 09:00 therefore does not fire straight away for
  the morning that has already gone by; it waits for the next crossing. Manual
  runs are the recovery for a day no automatic run picked up.
Nothing here retries, sweeps an older unfinished day, or reads a day note.
"""

import datetime
from typing import Optional

from .schedule import Schedule

# The Recording Modes that record anything at all. ``off`` means nothing was
# written, so there is never a day for the cleanup to take.
_RECORDING_MODES = ("long-living", "follow-schedule")

_SECONDS_PER_DAY = 24 * 60 * 60


def last_end_of(
    schedule: Schedule, recording_day: datetime.date
) -> Optional[datetime.datetime]:
    """Return the exclusive end of *recording_day*'s latest Time Range.

    A Time Range belongs to the day on which it *began*, which is what makes a
    range crossing midnight end on the next calendar day. The latest end is
    therefore found by anchoring each range that begins on *recording_day* to
    that date and taking the furthest moment it reaches.

    ``None`` means no Time Range begins on that day at all, which happens for a
    Schedule with gaps between its days.
    """
    midnight = datetime.datetime.combine(recording_day, datetime.time())
    last_end: Optional[datetime.datetime] = None
    for entry in schedule.entries:
        if recording_day.weekday() not in entry.days:
            continue
        for time_range in entry.ranges:
            length = time_range.end - time_range.start
            if length <= 0:
                # A range whose end is not after its start crosses midnight.
                length += _SECONDS_PER_DAY
            end = midnight + datetime.timedelta(seconds=time_range.start + length)
            if last_end is None or end > last_end:
                last_end = end
    return last_end


class CleanupTrigger:
    """Decide which Recording Day, if any, the clock hands over right now.

    The trigger is fed every monitor cycle and remembers just enough between
    two looks to notice the two moments that matter: the last instant inside an
    allowed period, and the previous clock reading. It holds no cleanup state
    and never starts anything; :meth:`consider` returns a date or ``None``.
    """

    def __init__(self) -> None:
        self._previous_moment: Optional[datetime.datetime] = None
        self._last_inside: Optional[datetime.datetime] = None
        # The days this run has already handed over. One automatic run covers
        # exactly one day, and no day is ever offered twice in one run; a set
        # keeps that true even when a Schedule names days out of order.
        self._handed_off_days = set()

    def consider(
        self,
        moment: datetime.datetime,
        schedule: Optional[Schedule],
        recording_mode: str,
        cleanup_time: datetime.time,
    ) -> Optional[datetime.date]:
        """Return the Recording Day to clean now, or ``None`` for "nothing"."""
        if recording_mode not in _RECORDING_MODES:
            # None of this run's recording modes wrote a Clip, so there is no
            # day to clean and no clock to watch. A last instant seen inside a
            # period is forgotten too: a mode switched back on later must not
            # act on an instant from before the pause.
            self._previous_moment = moment
            self._last_inside = None
            return None

        if recording_mode == "follow-schedule" and schedule is not None:
            day = self._day_left_by_schedule(moment, schedule)
        else:
            # The clock path has no use for an instant seen inside a period, and
            # a Schedule that comes back must not act on one from before the gap.
            self._last_inside = None
            day = self._day_left_by_clock(moment, cleanup_time)

        self._previous_moment = moment

        if day is None or day in self._handed_off_days:
            return None
        self._handed_off_days.add(day)
        return day

    # -- Follow-schedule: the day's last Time Range just ended -----------

    def _day_left_by_schedule(
        self, moment: datetime.datetime, schedule: Schedule
    ) -> Optional[datetime.date]:
        """Answer on the allowed-to-not-allowed change only.

        The last instant seen inside a period is the one whose Recording Day
        is cleaned: the moment after the end already has its own plain date and
        would name the wrong day for a range that crossed midnight.

        A gap between two ranges of the same day is not the end of that day, so
        the clock also has to be past the day's latest range end. Without that
        check a day with a lunch break would be cleaned at lunch time.
        """
        if schedule.is_allowed(moment):
            self._last_inside = moment
            return None

        if self._last_inside is None:
            # The automator started outside every period: there is no change
            # here to act on, and no earlier instant to name a day from.
            return None

        last_inside = self._last_inside
        day = schedule.recording_day(last_inside)
        last_end = last_end_of(schedule, day)
        if last_end is not None and moment < last_end:
            # Still a later Time Range to come on this day. The last instant
            # seen inside is kept: if the machine sleeps through that later
            # range, the first cycle after it still names the right day.
            return None
        self._last_inside = None
        return day

    # -- Long-living and no Schedule: the clock reaches the setting ------

    def _day_left_by_clock(
        self, moment: datetime.datetime, cleanup_time: datetime.time
    ) -> Optional[datetime.date]:
        """Answer once, when the clock crosses the configured time.

        The crossing is tested on real moments rather than on the hour alone,
        so a machine that slept through 04:00 still fires on the first cycle
        after it wakes. A run whose first cycle is already past the setting
        fires nothing: that day's automatic chance has gone, and the hand run
        is the recovery.

        The day cleaned is the calendar day before the one the clock is now in:
        at 04:00 Tuesday the day that just ended is Monday. The Schedule does
        not move this answer; it decides which folder a Clip belongs to, not
        which day has finished.

        The very first cycle after a long sleep is treated as a start: there is
        no earlier reading to measure a crossing against, so nothing fires.
        """
        if self._previous_moment is None:
            return None

        reached = datetime.datetime.combine(moment.date(), cleanup_time)
        if not (self._previous_moment < reached <= moment):
            return None
        return moment.date() - datetime.timedelta(days=1)
