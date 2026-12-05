# Telegram Automator

A Windows automation context that keeps Telegram and a target window positioned, sized, and running via a persistent monitor loop.

## Language

**Primary Window**:
The Telegram window that the automator launches, resizes, and clicks inside. Found by its exact title, named by `PRIMARY_WINDOW_TITLE` (default `Telegram`), so a community fork works the same way.
_Avoid_: Main window, Telegram app

**Working Size**:
The Primary Window's fixed 800x600 (100%-scale pixels) size after every launch and every Tray Restore. Not a setting: the Click Targets are measured against exactly this size.
_Avoid_: Window size, default size

**Tray Restore**:
Bringing the Primary Window back on screen after Telegram hid it in the tray, where it is hidden rather than minimized, then putting it back at its Working Size.
_Avoid_: Unhide, unminimize (both suggest a taskbar restore)

**Target Window**:
The secondary window, identified by its exact title, that the automator moves and resizes after the Click Sequence.
_Avoid_: Second window, secondary window

**Click Sequence**:
A fixed list of three clicks made at pixel offsets from the Primary Window's top-left corner; running it is what brings the Target Window into existence.
_Avoid_: Actions, clicks

**Click Target**:
One measured pixel offset from the Primary Window's top-left corner, expressed in 100%-scale pixels; the automator converts it to real pixels using the current Scale Factor. Environment-specific and tuned manually per machine.
_Avoid_: Touch target, coordinate

**Scale Factor**:
The primary screen's display scaling multiplier (1.0, 1.5, 2.0, ...), read from Windows at runtime, never changed by the automator. All configured sizes and coordinates are in 100%-scale pixels and are multiplied by the Scale Factor before use.
_Avoid_: DPI, scaling percentage

**Setup Sequence**:
Launch Primary Window, run the Click Sequence, then position and resize the Target Window. Run when the Primary Window process is absent.
_Avoid_: Initialization, bootstrap

**Click Retry**:
Re-running the Click Sequence to recreate a missing Target Window, without restarting the Primary Window.
_Avoid_: Re-setup, re-click

**Recovery**:
Killing the Primary Window process and relaunching it, used when Click Retry cannot restore the Target Window.
_Avoid_: Restart, reset

**Cooldown**:
The wait period after Recovery before the monitor loop checks again.
_Avoid_: Delay, backoff

**Click Delay**:
The pause after each click of the Click Sequence before the next one, taken from settings; a longer one gives a slow machine time to react. Distinct from the Cooldown, which follows Recovery.
_Avoid_: Click speed, click interval

**Rotation**:
The orientation of the primary screen in degrees (0, 90, 180, 270); the automator enforces the configured Rotation alongside resolution.
_Avoid_: Orientation, tilt

**Launch Arrangement**:
The screen's Rotation and size as they were when the automator started. Read once, before the first screen fix can change anything, and put back on the way out, so the user's own screen settings return when the run ends.
_Avoid_: Default screen, original settings

## Scheduling

**Schedule**:
An optional file listing when the automator may run. Multiple entries are allowed; if any entry matches, the automator runs. A missing file means "always allowed".
_Avoid_: Timetable, whitelist

**Schedule Entry**:
One item in the Schedule: a day key (a single day name, a day span, or "all") mapped to one or more Time Ranges. Every entry needs at least one Time Range; an empty list is a broken file, not a whole-day entry.
_Avoid_: Rule, slot

**Time Range**:
A start and end clock time inside one Schedule Entry, using the computer's own clock. Start counts as inside; end counts as outside. May cross midnight.
_Avoid_: Interval, window (collides with windows on screen)

**Allowed Period**:
A stretch of clock time when running is permitted, computed from matching Schedule Entries.
_Avoid_: Active time, window

**Shutdown**:
Stopping the Primary Window process because the time left the Allowed Period; the Target Window closes with it. The automator itself keeps running and waits for the next Allowed Period.
_Avoid_: Exit, quit, close the app (they wrongly suggest the automator stops)

**Suspend**:
The quiet state while outside any Allowed Period: no Primary Window running, no window work, only clock checks.
_Avoid_: Sleep mode, idle

## Recording

**Recording**:
Capturing the live stream straight from the network and writing it to disk, done by the automator on its own computer. Independent of the Primary Window and the Target Window: it survives Recovery and Click Retry.
_Avoid_: Taping, capture session

**Clip**:
One recorded file covering a stretch of stream. A Clip is closed properly so it plays on its own, and is named by the moment it started. A Clip belonging to a List Recording also begins with the person's Clean Name and uses a two-digit year, and sits in that person's own folder.
_Avoid_: Segment, chunk, part, video file

**Recording Mode**:
The setting deciding when recording happens. Exactly one of three values: off, Long-living, or Follow-schedule.
_Avoid_: Record setting, capture mode

**Long-living**:
A Recording Mode where recording runs day and night and never consults the Schedule, even while the automator Suspend.
_Avoid_: 24/7 mode, continuous mode

**Follow-schedule**:
A Recording Mode where recording is allowed only inside an Allowed Period. When the period ends the recording stops and closes its Clip; at the next period start a fresh Clip begins.
_Avoid_: Scheduled mode, timetable mode

**Recording Stop**:
Closing the current Clip and waiting, because the Allowed Period ended under Follow-schedule. Distinct from Shutdown, which concerns the Primary Window only.
_Avoid_: Recording shutdown

**Recording Resume**:
Starting a fresh Clip at the start of the next Allowed Period under Follow-schedule.
_Avoid_: Recording restart

**Stream Check**:
The automator's look at the stream's playlist before recording starts, to find the newest segment that really exists, so recording always begins on real data. Runs again on every reconnection.
_Avoid_: Probe, availability test

**Current Clip**:
The Clip the recorder is writing right now. The automator announces its name once, in the log, each time it changes.
_Avoid_: Open file, active recording

**Reconnection**:
The automatic restart of the recording after the stream drops or the recorder stops. It always begins a fresh Clip and repeats until recording is stopped for good — except for a List Recording, which stops after the Retry Limit.
_Avoid_: Reconnect loop, retry

**Disk Stop**:
Stopping recording because the disk is critically low on space, after a warning. No Clip is ever deleted for the user.
_Avoid_: Cleanup, eviction

## Broadcasting

**Broadcast**:
Sending the whole screen out to a stream site through OBS Studio, for viewers, driven by the automator. It follows the Schedule and is independent of Recording: one writes files, the other sends pictures out.
_Avoid_: Live stream, going live, stream (it collides with the streams being recorded)

**Broadcast Switch**:
The one setting that allows broadcasting. On, the stream follows the Schedule; off, the automator stops any stream it finds and closes OBS, and never opens one itself. It also decides whether there is any outgoing stream to record: with it off nothing is recorded from the stream address, while List Recordings carry on.
_Avoid_: Broadcast mode, streaming toggle

**Broadcast Check**:
The automator's look at OBS's stream state during every monitor cycle, to catch a dropped stream or a dead OBS. Not the **Stream Check**, which belongs to Recording and reads a playlist.
_Avoid_: Stream check, health check

**Silent OBS**:
OBS that sits on the disk but says nothing over its remote control — refusing, timing out, or rejecting the password. The only state that ever leads to killing it.
_Avoid_: Hung, crashed, unresponsive

**Restart Budget**:
The three OBS reopenings the automator may perform inside one Allowed Period, counted afresh at the start of each period. Spent, the automator keeps trying the stream but never kills OBS again until the next period.
_Avoid_: Retry limit (it belongs to List Recording), restart cap

## List Recording

**Stream List**:
The live answer from the local list address: one entry per person who is streaming right now, each carrying that person's stream address. It is re-read every few seconds, and an entry's presence is the only signal that the person is streaming.
_Avoid_: User list, roster, directory

**Listed Person**:
Someone present on the Stream List, known by their display name. Appearing and disappearing is what starts and stops their recording.
_Avoid_: User, client, viewer, account

**List Recording**:
The recording of one Listed Person's stream. Held by one recorder child of its own, independent of every other Listed Person, so several run at the same time.
_Avoid_: Multi recording, batch capture, session

**Clean Name**:
A Listed Person's display name after the characters Windows refuses are replaced and spaces become underscores. It names that person's folder and leads their Clip names, and it is unique within one run.
_Avoid_: Sanitized name, safe name, slug

**Person Folder**:
The folder holding one Listed Person's Clips, directly inside the Clips folder and named by exactly that person's Clean Name, so folder and Clip name always agree. Made at that person's first start attempt and never moved or deleted; the automator's own Clips keep writing at the top level beside it.
_Avoid_: Subfolder, per-person folder, person directory

**Absence Grace**:
The tolerance for a Listed Person missing from the Stream List: two replies in a row is what stops their recording, because one missing reply is not proof that they left.
_Avoid_: Timeout, debounce, cooldown

**Retry Limit**:
The two reconnection attempts a List Recording gets after its stream drops. When both fail, the person becomes Given Up.
_Avoid_: Max tries, backoff cap

**Given Up**:
A Listed Person whose recording stopped after the Retry Limit and is no longer retried while they stay listed. They are recorded again only after leaving the Stream List and coming back, or after their stream address changes.
_Avoid_: Failed, dead, errored

**List Recorder**:
The separate program that keeps one List Recording per Listed Person. It reads no Schedule and no Recording Mode; the only setting it shares with the automator is the Clips folder. While the List Recorder Switch is on, the automator starts it, keeps it alive, and stops it when its own run ends; with the switch off a person starts it by hand, exactly as before.
_Avoid_: Multi recorder, stream farm, bulk recorder

**List Recorder Switch**:
The one setting that allows the automator to run the List Recorder. On, the automator starts it, adopts a copy already running, and restarts it when it dies; off, the automator never looks for, adopts, starts, or stops one.
_Avoid_: List mode, list recording switch, streams toggle

## Daily organization

**Recording Day**:
The day a Clip belongs to, set by the Schedule and not by the calendar: a Clip that lands after midnight inside a Time Range that started the previous day belongs to that previous day. With no Schedule, the day simply starts at midnight.
_Avoid_: Calendar day, folder date

**Day Folder**:
The folder holding one Recording Day's recordings, named by the folder prefix plus that Recording Day's date. Person Folders sit inside it, and the screen recording's Clips sit at its top level.
_Avoid_: Date folder, daily folder

**Daily Cleanup**:
The end-of-day run that closes every Clip of one Recording Day properly, merges each person's Clips into one Merged Clip, and tidies that person's folder. The automator runs it after the day's recording session ends, and it can also be run by hand.
_Avoid_: Cleanup pass, post-processing

**Merged Clip**:
The file a person's day ends with: a run of that person's Clips for the Recording Day that match each other, in order, carrying the creation time of the first Clip. A day whose stream settings changed ends with more than one.
_Avoid_: Combined file, daily video

**Original Clip**:
A Clip exactly as the recorder wrote it. The Daily Cleanup never destroys one: after a successful merge it goes to the Windows recycle bin.
_Avoid_: Raw file, source file

**Fixed Copy**:
The temporary, properly closed copy of a Clip that the Daily Cleanup merges and then discards, carrying its own creation time. Never the only copy of anything.
_Avoid_: Working file, temp clip

