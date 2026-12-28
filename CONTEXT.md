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
The secondary window, identified by its exact title, that the automator moves and resizes after the Click Sequence. Clamped against the screen's live size, never against a setting.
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

**Foreground Lock**:
Windows refusing to hand the front to a program the person is not looking at. It leaves no error number behind, which is why the window library words the empty slot as "the operation completed successfully" — a refusal, never a failed click.
_Avoid_: Fake error, focus bug

**Quiet Click**:
The default way the automator raises the Primary Window: put it on screen if it is hidden or minimized, never ask for the front, and click. Whatever the person is doing keeps the front, which is fine because a mouse click lands on whichever window is topmost under it.
_Avoid_: Silent click, passive raise

**Force To Front**:
The other raise mode, chosen by one setting: Telegram is pulled over whatever the person is doing once per click run — not once per step — so the window pops in front and, when Windows allows the switch, ends focused. Needed only for a control that really wants the keyboard.
_Avoid_: Aggressive mode, focus stealing

**Occlusion Guard**:
The automator's two questions about one Click Target, asked right before its click: does that pixel lie inside the Primary Window's own rectangle at all, and which window sits on that pixel. A pixel beside the window is just as unreachable as one a window covers. When the answer is another window, the guard lifts the Primary Window above every ordinary window — which needs no front — and asks again.
_Avoid_: Focus check, hit test

**Covered Click Target**:
A Click Target that cannot be shown to be on top of the Primary Window: another window sits over it, the pixel lies outside the window's rectangle, or the question itself cannot be answered. Uncovered and clicked when the guard can lift Telegram above the coverer, and a real failure — in plain words — in every other case.
_Avoid_: Blocked click, missed click

**Raise Result**:
What one raise of the Primary Window really achieved: on screen and, when the force mode asked for it, in front. A refused front is a false in it, never a failure. It claims nothing about the Click Targets: each one is asked about on its own turn, right before its click.
_Avoid_: Raise status, return value

**Screen Fix**:
The per-cycle guard that keeps the primary screen at the configured Rotation and size: it reads the screen, corrects it with three moves in a fixed order — turn to Rotation 0, set the size there, turn to the configured Rotation — and puts the Launch Arrangement back when the run ends. It never sets the size on a sideways screen, and it decides by the resolution tool's own words because that tool's exit code says nothing. It is on by default; the Screen Fix Switch turns the whole of it off, and while it is off the screen is an Unmanaged Screen and one startup line says so.
_Avoid_: Screen Guard, screen enforcement

**Screen Fix Switch**:
The one setting that decides whether the Screen Fix runs. On (the default) is what every existing setup already does. Off means the automator leaves the screen alone completely — no per-cycle check, no Launch Arrangement reading, no restore — and says so in one startup line, plus one line naming a screen that does not match the settings. It is read once at startup and is not re-read.
_Avoid_: screen toggle, resolution switch

**Unmanaged Screen**:
The primary screen while the Screen Fix Switch is off. Nothing corrects it per cycle and nothing puts it back; it is read once at startup, only to say whether it already matches `SCREEN_RESOLUTION` and `SCREEN_ROTATION`. The Target Window is still clamped against it, because that clamp uses whatever size Windows reports at that moment.
_Avoid_: raw screen, untouched screen, guest screen

**Rotation**:
The orientation of the primary screen in degrees (0, 90, 180, 270); the automator enforces the configured Rotation alongside resolution while the Screen Fix Switch is on.
_Avoid_: Orientation, tilt

**Launch Arrangement**:
The screen's Rotation and size as they were when the automator started. Read once, before the first screen fix can change anything, and put back on the way out, so the user's own screen settings return when the run ends. Not read at all while the Screen Fix Switch is off.
_Avoid_: Default screen, original settings

**Console Accent**:
Windows-only terminal coloring applied at the final console destination to severity/status labels only: green ready/success, yellow warning/hold, red error/refusal. Each stream is detected independently, nonempty `NO_COLOR` disables both, and redirected/unsupported streams, logs, notes, reports and CSV stay plain. It never changes text, routing, prompts or exit codes; Android has no color dependency.
_Avoid_: Colored log, ANSI output

## Scheduling

**Schedule**:
An optional file listing when the automator may run. Multiple entries are allowed; if any entry matches, the automator runs. A missing file means "always allowed".
_Avoid_: Timetable, whitelist

**Schedule Entry**:
One item in the Schedule: a day key (a single day name, a day span, or "all") mapped to one or more Time Ranges. Every entry needs at least one Time Range; an empty list is a broken file, not a whole-day entry.
_Avoid_: Rule, slot

**Special Date**:
A Schedule key naming one local calendar date (day-first numeric or English month wording, plus the literal `N|nov 16` alias). It replaces that date's ordinary starts and incoming overnight tails; an empty range list is a Holiday Closure. Yearless dates roll locally; explicit years never roll.
_Avoid_: Holiday key, date exception

**Date Override**:
The effective ranges a Special Date supplies for its local date. An override replaces all ordinary starts on that date and suppresses every incoming tail; a following date's override clips a crossing range at midnight.
_Avoid_: Date rule, override

**Holiday Closure**:
A Special Date with an empty range list: no Allowed Period and no outgoing range on that date. It uses normal Shutdown/Suspend and never exits or reboots the Automator, overrides the Broadcast Switch, or stops Long-living or List Recording.
_Avoid_: Day off, closed schedule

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

**Planned Windows Reboot**:
An opt-in Automator-requested restart of the whole computer, separate from Schedule Shutdown/Suspend, Recovery, OBS and helper restarts. It waits for elapsed Windows boot uptime and a Maintenance Window, performs a verified Reboot Handoff, and requests Windows restart at most once per boot identity. The ordinary Schedule contract of ADR-0002 is unchanged: this is the sole separately opted-in exception, and the logon task brings back a visible process after sign-in, never after ordinary Suspend.
_Avoid_: Auto restart, scheduled exit

**Maintenance Window**:
A fixed 30-minute local wall-clock interval, inclusive start and exclusive end, wrapping midnight if needed; intervals under one day get a second window 12 wall-clock hours later. It limits when a Planned Windows Reboot may be requested and never changes an Allowed Period or names a Recording Day.
_Avoid_: Allowed Period, reboot hour

**Reboot Handoff**:
The durable preparation, cooperative stop (with optional bounded force-close of provably owned hung workers), submission, refusal/uncertainty and new-boot recovery path for a Planned Windows Reboot. It never forcibly stops foreign, manual or uncertain workers, never completes a Recording Day or creates a cleanup offer, and holds affected starts after an accepted or uncertain request until a new boot identity clears the hold.
_Avoid_: Shutdown, stop task

## Recording

**Recording**:
Capturing the live stream straight from the network and writing it to disk, done by the automator on its own computer. Independent of the Primary Window and the Target Window: it survives Recovery and Click Retry.
_Avoid_: Taping, capture session

**Clip**:
One recorded file covering a stretch of stream. A Clip is closed properly so it plays on its own, and is named by the moment it started. A Clip sits in the Day Folder of its Recording Day. A Clip belonging to a List Recording also begins with the person's Clean Name, uses a four-digit year, and sits in that person's own folder; its date is the Recording Day, so a Clip starting after midnight inside a crossing Time Range carries yesterday's date. A screen Clip keeps the calendar date in its name. A Clip is written crash-safe: killed mid-write it stays readable, because the recorder hands the file writer the fragmented-output flags. Dropping those flags is a regression, not a style choice.
_Avoid_: Segment, chunk, part, video file

**Recording Mode**:
The setting deciding when recording happens. Exactly one of three values: off, Long-living, or Follow-schedule.
_Avoid_: Record setting, capture mode

**Long-living**:
A Recording Mode where recording runs day and night, including while the automator is in Suspend. It never consults the Schedule for *when* to record; the Schedule still names the Recording Day each Clip is filed under when one exists.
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
The folder holding one Listed Person's Clips for one Recording Day, directly inside that day's Day Folder and named by exactly that person's Clean Name, so folder and Clip name always agree. Made when that person's first recording of the day starts. When the Daily Cleanup has turned the person's Clips into the day's file and that file has been moved to the top of the Day Folder, the folder itself goes to the Windows recycle bin — provided it holds nothing any more; a folder that still holds a file stays and is named in the day note. It is never hard-deleted and never moved anywhere else.
_Avoid_: person directory, streamer folder

**Recording Claim**:
The durable record, kept outside the recyclable Person Folder, that ties one exact username and written Clean Name to one Recording Day and one Person Folder by the folder's physical identity, plus a reservation of the first Clip filename. It lets a later start recognize its own folder without adopting an unclaimed folder, and keeps a departed person, a restart, or a recycled folder from handing that day's name to someone else.

_Avoid_: folder lock, ownership file

**Absence Grace**:
The tolerance for a Listed Person missing from the Stream List: two replies in a row is what stops their recording, because one missing reply is not proof that they left.
_Avoid_: Timeout, debounce, cooldown

**Retry Limit**:
The two reconnection attempts a List Recording gets after its stream drops. When both fail, the person becomes Given Up.
_Avoid_: Max tries, backoff cap

**Given Up**:
A Listed Person whose recording stopped after the Retry Limit and is no longer retried while they stay listed. They are recorded again only after leaving the Stream List and coming back, or after their stream address changes.
_Avoid_: Failed, dead, errored

**Publisher ID**:
The optional Publisher ID from the Stream List (the publisher's Telegram account number), a canonical decimal string (`1`–`1099511627775`) or unknown. It is evidence for policy matching and the Recording Identity CSV only: it never appears in media names, transfers a claim, adopts an unclaimed folder, backfills old media, or overrides exact-name ownership. A malformed ID makes that item ineligible; conflicting known IDs for one exact name hold that name.
_Avoid_: Account ID, user number, account key

**Recording Identity CSV**:
The fixed UTF-8 file `recording-identity.csv` at the top of a Day Folder, written only by List Recording when an authorized child first confirms its own nonempty Clip. Rows carry the latched Recording Day, local start timestamp with offset, validated ID or blank, exact username and first-Clip relative path; confirmed events are durable and published atomically. Cleanup ignores it; it is observation evidence, not media or a roster, and its fields should be imported as text in spreadsheets.
_Avoid_: Roster, user list, metadata file

**Recording Policy**:
The optional live allow/deny rules document for List Recording, selected as off, one explicit local absolute file outside the repository, or one private GitHub file with a validated cache. Deny matches on exact username globs or canonical Publisher IDs; otherwise empty allow lists admit everyone and nonempty allow lists need a match. Username selectors are whole, case-sensitive, trimmed globs (`*`, `?`, backslash escapes only); policy cannot bypass path/identity holds, disk guards, Schedule rules, absence or Retry Limit. Edits apply on refresh; stale or invalid data holds new starts, never stops a running child for failure alone, and expiry never clears an exclusion.
_Avoid_: Whitelist, block list, filter file

**List Recorder**:
The separate program that keeps one List Recording per Listed Person. It reads no Recording Mode, and reads the Schedule file only to answer which Recording Day a Clip belongs to — never to decide when recording runs. It shares the Clips folder, the Day Folder prefix, and the log level with the automator. While the List Recorder Switch is on, the automator starts it, keeps it alive, and stops it when its own run ends; with the switch off a person starts it by hand, exactly as before.
_Avoid_: Multi recorder, stream farm, bulk recorder

**List Recorder Switch**:
The one setting that allows the automator to run the List Recorder. On, the automator starts it, adopts a copy already running, and restarts it when it dies; off, the automator never looks for, adopts, starts, or stops one.
_Avoid_: List mode, list recording switch, streams toggle

## Daily organization

**Hardware-only**:
The manual Windows Daily Cleanup opt-in (`--hardware-only`, one invocation only, never saved or used by automatic cleanup) in which every new video encode must be bound to one proved hardware target, with no software video encoder fallback. Decode, filters, audio, copying and proof checks may still use the CPU. A missing target refuses with exit code `1` before the day note or media is touched; removing the option restores ordinary cleanup.
_Avoid_: GPU mode, forced encoding, saved hardware setting

**Target**:
One proved hardware encoder choice for Daily Cleanup: a physical adapter, backend, explicit selector, codec and cleanup picture recipe that produced a disposable Clip with independently verified picture, sound, decoding and positive binding evidence for the current invocation. Listings, successful initialization and exit status alone never prove a target; an exact pin filters targets and never renames one.
_Avoid_: GPU, device (without adapter identity), advertised encoder, probed device

**Hardware Group**:
One Windows Cleanup Group run as a unit on one proved hardware target: all new encoded picture artifacts for that person's day use the same target, while different groups may run concurrently on different physical adapters. At most one group is in flight per physical adapter, independent groups report in existing group order, and a failed group gets at most one whole-group replacement on another allowed target in fresh scratch.
_Avoid_: job, work item, GPU thread, encoding batch

**Recording Day**:
The day a Clip belongs to, set by the effective Schedule (including Special Dates and clipped tails) and not by the calendar: a Clip that lands after midnight inside a surviving Time Range that started the previous day belongs to that previous day, and among overlapping ranges the earliest actual start owns the day. A moment outside every effective Time Range, and every moment with no Schedule file, takes its plain calendar date. Latched by the recorder at each recording start, so a Schedule edited mid-day never moves a Clip that is already open. The identity CSV never replaces this latch.
_Avoid_: Calendar day, folder date

**Day Folder**:
The folder holding one Recording Day's recordings, named by the folder prefix plus that Recording Day's date. Person Folders sit inside it while they hold work; a person's finished day file sits at its top level, beside the screen recording's Clips and any nameless Clips.
_Avoid_: Date folder, daily folder

**Daily Cleanup**:
The end-of-day run that closes every Clip of one Recording Day properly, turns each person's Clips into that day's one file (re-encoding and merging several, or closing a single one), moves that file to the top of the Day Folder, sends the Clips and the emptied folder to the Windows recycle bin, and writes the day note. A day it could not finish is left exactly as it was. The automator runs it after the day's recording session ends, and it can also be run by hand. It is never a space-maker: it recycles Originals but frees nothing until the bin is emptied.
_Avoid_: Cleanup pass, post-processing

**Processing Gate**:
The one answer to "may the Daily Cleanup's processing begin now, and may it keep going?", sitting beside the disk rule and never overriding it. One selector setting picks which rule answers: the Schedule rule (hold while the clock is inside an Allowed Period), the Count rule (begin only while fewer recordings are running than the threshold allows), or off (nothing holds and the processing runs unguarded). With no Schedule file the Schedule rule reads "always inside" and always holds. When the gate turns hostile mid-run, the Current Day File is finished first and only then does the processing hold; when it turns light again, the processing waits until the rule has stayed light for a settling stretch (one setting) before it begins or resumes. A hold only ever waits: it never gives a day up, and the hand run stays the only recovery.
_Avoid_: processing window (collides with windows on screen), cleanup gate, start gate (the gate also says whether the processing may keep going)

**Current Day File**:
The one person's whole day that the Daily Cleanup is building right now: their Clips of that Recording Day, every piece written for them, and the day file they end with. A person's day is built in one unbroken stretch of work, and the Processing Gate never holds inside one: when the gate turns hostile, the run finishes the Current Day File and only then does the processing hold. A person whose day is settled has a Current Day File too, and no file at the end.
_Avoid_: current video (the user's own word for it), current Clip (that is the recorder's), job, work item

**Exact Presented Endpoint**:
The instant after the last presented picture interval or sound sample on one common movie timeline, kept as an exact Fraction from integer ticks, time bases, edit/discard flags and sample counts. Header durations, packet file order, decode progress and count divided by 30 are checks or leads, never proof of an endpoint; missing final duration or contradictory timing makes the proof unavailable.

**Exact Sound-End Proof**:
A read-only check of one artifact's exact presented endpoints on its own timeline. A native copied picture is proved against its actual native intervals; a re-timed 30-a-second picture is proved against the day grid plus the admitted input's independent native and converted counts and coverage; a joined picture must tile across its joins. The existing sound-end band judges the signed difference, and an unavailable or refused proof never authorises a rewrite or promotion.

**Sound Correction**:
At most one sample-addressed rewrite of a refused scratch artifact's kept sound to the proved picture endpoint, using the admitted Original's normalised sound once and the staged picture unchanged. It runs only after the baseline's real sound overlap is corroborated by decoded coverage and content, and when the new effective sample plan differs safely; an equivalent plan, missing proof or other failed required row holds without a write.

**Baseline Corroboration**:
Decoding both the admitted source sound over the overlap and the baseline artifact's sound over the same overlap, then checking their decoded sample coverage agrees with the overlap and their level and content agree within explained encoding tolerance. Positive overlap and the same start alone are not corroboration.

**Unrecorded Adoption**:
Recording a day file found at the top of a Day Folder that the note does not name, without moving or rebuilding it, only after its exact name, full picture/pending-set proof and fresh exact final-name sound-end proof pass. On Windows a single-Clip re-timed output uses the re-timed exact route with the admitted input's counts and coverage; Android keeps its receipt-backed contract.

**Day Box**:
The one picture size a person's day file is written in — wide (1280×720), portrait (720×1280), or square (1280×1280) — chosen once per person-day from the picture shapes surveyed before anything is written: a day that mixes portrait and landscape, or that holds a picture whose shape could not be read, takes the square, which never crushes either orientation. Every Fixed Copy and every Built Picture follows it, and it is never re-decided Clip by Clip.
_Avoid_: output size, resolution, frame size, canvas
_Parked swap (ticket 03, Variant A): the middle clause becomes "a day that mixes portrait and landscape takes the square; a shape the survey could not read does not count" — one paragraph plus one clause. The day note's square-day line reads "written square with black bars (the day mixes shapes, or one shape could not be read)"; the shorter "written square with black bars (the day mixes shapes)" is a one-string swap. The encoding-settings effort's spec, section 6, lists every parked swap and its cost._

**Stretch**:
Scaling a picture to fill the Day Box corner to corner, keeping none of its true proportions — the whole picture stays visible, but people can look wider or narrower. The one fitting mode of a day of one format; a picture that already matches the box is unchanged by it.
_Avoid_: resize, scale, fill, distort

**Merged Clip** (the day file):
The one file a person's Recording Day ends with: all of that person's Clips for the day, in order, carrying the creation time of the first Clip, and named `<Clean Name>_<YYYYMMDD>_<HHMMSS>.mp4`. Several Clips have their picture re-encoded into the day's Day Box and are joined, so a day whose stream settings changed mid-day still ends with one uniform file rather than one per run. The format is the day's Day Box — wide (1280×720) or portrait (720×1280) for a day of one orientation, square (1280×1280) for a day that mixes them — chosen once from the shapes surveyed before any copy is written, never from the first Clip's picture. A day of one format is stretched to fill its box — scaled corner to corner, keeping none of its proportions — while a day that mixes them or holds an unreadable shape is fitted at its true proportions with black bars; a picture that already matches the box exactly is unchanged either way. A single-Clip day follows the same rule: its picture is copied untouched only when it is exactly the Day Box, and is rebuilt into the Day Box like any other Clip's otherwise. The picture is H.265 first (the encoder's own default profile and colours), falling back to H.264 only when no H.265 rung works; a picture copied untouched keeps the recorder's own codec. Its length is its pictures' length; its sound ends with its pictures, and sound recorded after the last picture is not in it. When it has passed every check it is moved out of the person's folder to the **top of that Recording Day's Day Folder**, where it sits beside the screen Clips, and the day note names it there. It is the sign that the person's day is finished. A healed day file carries no marker in its name; the day note records what was repaired.
_Avoid_: Combined file, daily video
_Parked swap (ticket 04, Variant A): this rule block and the codec sentence change — a wide one-Clip day keeps its own shape and the recorder's H.264, and the day file's shape depends on how many Clips it came from; one rule block plus one codec clause._

**Original Clip**:
A Clip exactly as the recorder wrote it. The Daily Cleanup never destroys one: after a successful day — whether clean or healed — and after a one-Clip day is closed, it goes to the Windows recycle bin; so does the person's folder once it is empty. A proved payload-free Stub is the explicit exception: on Windows it may be recycled only after recorded final-name success or a recorded no-output Settled Day where every input settled, and re-proved before any later move. A Pictureless Original — an MP4 holding only sound and no picture — is broken: it is left out of the day and goes to the recycle bin under the same safety checks. A Clip that could not be read, or that could not be moved to the bin, stays exactly where it lies and is named in the day note.
_Avoid_: Raw file, source file

**Cleanup Group**:
The Windows Daily Cleanup unit of existing named inputs: exact written Clean Name plus Recording Day parsed from the Clip filename, even across folders. Clip-name authority replaces containing-folder authority only for grouping existing named Windows cleanup inputs; it does not authorize legacy moves, Android changes, recorder claims or automatic historical reassignment. Ambiguous roles, duplicate starts/basenames, linked inputs, wrong days and unproved historical overlap hold the group.
_Avoid_: Person Folder group, same-name folder

**Fixed Copy**:
The temporary, properly closed file the Daily Cleanup writes under a temporary name and verifies before it takes the day file's real name. It is the cleanup's own scratch, hard-deleted or renamed away once it passes, and never the only copy of anything. Compared with its Original's count measured the same way the copy was made: a copied picture is checked on its exact native count, while a re-timed picture is admitted only against a proved converted count (the count through the day's 30-a-second conversion) and a sound target proved on that same converted picture end; when either converted count is unavailable the proof is unavailable, never guessed from the native fallback.
_Avoid_: Working file, temp clip

**Scratch Repair Attempt**:
The one private owner of a complete attempt to write and prove one admitted scratch artifact: its baseline write and check, at most one unchanged retry, and either the Windows exact reread or one permitted targeted rewrite or Sound Correction according to the route's closed rules. It returns a proved artifact with its proof, or a typed refusal, unavailable measurement or tool fault with the check's stage. It never owns an Original, a join, a final name, the day note or disposition.
_Avoid_: retry loop, repair job, scratch manager

**Picture Clock**:
The single continuous 30-a-second clock a re-timed picture follows from its first presented picture to its last. On Windows one re-timed write and the independent converted count normalise geometry and pixel format before the rate filter, keep the picture graph alive across in-Clip size changes, filter sound separately, and zero the clock once after conversion; a held source picture may span several grid slots. Android keeps its older timing policy. A clock reset or an unexplained gap is not repaired by synthesizing time.
_Avoid_: frame counter, FPS reset, timestamp shift

**Source Presentation Intervals**:
The picture intervals proved from a healthy Original's displayed order and timing. The ordinary path reads packet intervals; for the supported reordered MP4 case the separate proof verifies one unambiguous picture track, complete decode steps and composition offsets, and one continuous rate-1 media edit with at most a declared leading empty edit, matched one-to-one against decoded presented pictures. Each interior interval ends at the next verified composition start and the last at the independently proved edit endpoint. Ambiguous, incomplete, contradictory or over-limit evidence holds.
_Avoid_: decode intervals, packet durations

**Unit**:
One whole Clip, or one piece of a Clip that had to be cut into pieces. The healing ladder admits or drops units; a day is assembled from the units it admits.
_Avoid_: segment, chunk, part

**Healthy Clip**:
A Clip whose ordinary read decoded with zero failures. It never enters the healing ladder.
_Avoid_: good Clip, clean file

**Damaged Clip**:
A Clip that fails its ordinary read. It is healed, never refused.
_Avoid_: corrupt file, broken recording

**Healing ladder**:
The fixed, finite list of repair rungs a Clip is taken through. Every rung is tried at most once per Clip; the last rung is "drop".
_Avoid_: repair loop, retry chain

**Salvaged Piece**:
A clean piece cut out of a Damaged Clip, admitted to a day as a Unit. Distinct from Salvage scratch, which is everything the ladder writes and throws away; a Salvaged Piece is an input to the day and is named in the day note.
_Avoid_: recovered part, fragment

**Salvage scratch**:
Anything the healing ladder writes (pieces, rebuilds, re-encodes). It is the cleanup's own scratch, carries the existing temporary prefix, and may be hard-deleted once the day file passes — the same rule the Fixed Copy already has. Original Clips are never hard-deleted and never moved by healing.
_Avoid_: waste files, leftovers

**Missing Time**:
Picture time the healing ladder dropped because it was damaged, measured as the recorded span of each dropped piece, never as the difference between two file lengths. It never counts a tail that ended because the recorder died — nothing after that moment ever existed.
_Avoid_: lost time, gap

**Empty Clip**:
A Clip holding nothing that was ever recorded: a picture that is black and never changes, over silence. It is answered at the health read and never healed, it is never in a day file, and its length is never Missing Time, because nothing was ever there. Named once in the day note, its file is recycled with the day's other Originals once the day file has passed; a day made only of Clips that hold nothing is a Settled Day, and its files stay exactly where they lie.
_Avoid_: empty file, blank Clip, placeholder Clip

**Picture Rescue**:
On Android, keeping a Clip's real sound and building a black picture at its length when no picture of it can be kept. On Windows, picture-first cleanup supersedes this: a proved no-recoverable-picture Clip with real sound or other payload is omitted from the result and its Original is retained and reported protected, never given invented black picture or a sound-only result. Only a Clip with neither a real picture nor real payload is an Empty Clip or Stub as applicable.
_Avoid_: audio-only fix, black-video workaround

**Built Picture**:
The Android placeholder black picture written under kept sound: a placeholder of the day's own box and rate, never a recovered picture. On Windows it is removed from the Healed Day definition and never built over saved sound.
_Avoid_: fake frame, blank video, filler picture

**Settled Day**:
A day with no day file because nothing in it was ever recorded or readable: every Clip in it was settled — an Empty Clip, a proved payload-free Stub, a proved Pictureless Clip, or a Clip nothing could be read from. The day is finished rather than unfinished; Originals otherwise stay where they lie, except proved stubs and broken audio-only Pictureless Clips may be recycled on the explicit recorded all-settled no-output exception, and the run says the day is settled, never healed.
_Avoid_: empty day, failed day, skipped day

**Group File**:
One intermediate file the copying join writes for a group of **copies** before the day file exists; the cleanup's own scratch, never the only copy of anything. Groups are groups of copies, not of Clips: every Clip became a copy first, so a group is uniform by construction. Deliberately not called a "piece": a Unit is an input, a Group File is a product.
_Avoid_: piece, part file

**Healed Day**:
A day whose day file contains at least one unit that came from a Damaged Clip or that lost at least one Clip as `LOST`, or whose day also had a broken audio-only Pictureless Clip recycled. On Windows a Built Picture is not part of a Healed Day because picture-first cleanup omits broken pictureless Clips; Android keeps its own rule. A day whose Clips were all healthy is a clean day, and a day that produced no day file is a Settled Day, never a healed one.
_Avoid_: repaired day, salvaged day

**Done Day**:
A day whose day file passed every check: every piece in it passed its own check, its picture count is exactly the sum of those pieces' counts, its length lies within the sound frames its groups add, its sound ends with its pictures, it can be read under its final name, the picture time it keeps is at least half the day's recorded span, and its own numbers add up. Nothing else keys "done" — not which rungs ran, not whether the day was healed, not how many Clips it came from. It is the day whose file is promoted to the top of the Day Folder.
_Avoid_: finished day, complete day

**Day File Promotion**:
The last step of a finished person's day: the day file is moved from the person's folder to the top of the Recording Day's Day Folder, proved readable there, recorded in the day note, and only then are the Original Clips and the emptied Person Folder sent to the Windows recycle bin. Nothing is sent to the bin unless the move and the read-back both succeeded, paths and identities are revalidated, and a folder that still holds any file or active recording reservation is never sent. A proved payload-free Stub is the sole explicit exception allowed to recycle on a recorded all-settled no-output day without a day file, after final-name proof or that settled record and fresh re-proof.
_Avoid_: Export, upload, archive

**Recovery Record**:
A record supplied by an operator in a Day Folder's recovery ledger, `cleanup-recovery.json`, from contemporaneous evidence that one already recorded day file was built from specific Original Clips. It names the exact finished file and those exact Originals by relative path, physical identity and content hash, and authorizes disposing of only those named Originals; a missing, changed or ambiguous record proves nothing, and a record is never written automatically, never rewrites an archive, and never authorizes adopting, renaming or claiming anything else.

_Avoid_: history note, cleanup log

**Recovery Receipt**:
The durable record the phone cleanup writes for one person before publishing that person's finished day file. It binds the exact staged output and the exact eligible Originals, each by relative path, physical identity and content hash, so an interrupted run can be resumed or have its missing recycle mark restored for those exact files only. It is kept with the private recovery files and is never expired or rewritten automatically.

_Avoid_: recovery record (keep the operator-supplied Windows recovery record separate), receipt log

## Ultra-parallel cleanup

**Capacity Profile**:
The named managed collection under `%LOCALAPPDATA%\TelegramAutomator\CleanupCapacity` holding one measured evidence document, an editable requested policy, and an optional approval receipt. Measurement writes evidence and a proposed policy; review is read-only; approval records a receipt binding one exact review ID, evidence digest and policy digest; processing consumes only a fresh, approved snapshot. Nothing in a profile inspects a Day Folder.

_Avoid_: Settings file, hardware config

**Approved Snapshot**:
The immutable, freshly revalidated answer handed to ultra-parallel processing: this exact profile, review, evidence and policy digests, the approved slot limits, applicable contention domains, and one proved capacity target per enabled target key. It is built before the Day Folder is read and cannot be widened later; a changed adapter, tool, driver, recipe digest or absent approval holds before any Day Folder work.

_Avoid_: Cached policy, saved limits

**Proved Capacity Target**:
One approved Target inside an Approved Snapshot, rebound to the current machine by a fresh serial readiness proof: physical adapter key, encoder, backend, selector, Day Box and the canonical production recipe digest. Naming the same Day Box or encoder alone does not cover another physical binding or recipe.

_Avoid_: Hardware slot, approved GPU

**Production Recipe**:
The canonical versioned picture-writing contract for one Proved Capacity Target: Day Box and fitting mode, picture filter chain, pixel format, frame rate and clock, encoder arguments, explicit binding arguments, audio chain/codec/bitrate/sample-rate/channels, and mux metadata flags. Every hardware picture-writing step must match this exact template; a repair, rescue, alternate sound/encode branch or materially different argument template is not covered by naming the same Box.

_Avoid_: Encoder preset, video profile

**Slot**:
One counted concurrent child permission granted by the reviewed capacity limits. A video slot covers one hardware picture-writing child on a proved target; the fixed non-video slots cover CPU-side tool children such as probes and copies. A slot is released only after the child exit is confirmed; an unconfirmed exit keeps the permit held.

_Avoid_: Thread, worker count, core

**Admission**:
The bounded decision that lets one Cleanup Group enter the day-wide ultra-parallel window: it must fit the approved total/adapter/target slots, not overlap another admitted group's frozen Originals, source folders, physical file identities or destination slot, fit the space reserve, and respect stop/gate closure. A group is admitted once and released only when its attempt settles; at most one whole-group replacement may run after a qualifying hardware failure.

_Avoid_: Queue entry, job start

**Contention Domain**:
A named shared resource ceiling (for example an encoder backend or physical adapter grouping) that spans one or more target keys. Requested slots inside a domain are checked against the measured ceiling, and a runtime busy or adapter-loss outcome parks that domain so competing groups wait or use an allowed replacement target instead of oversubscribing it.

_Avoid_: GPU pool, device group

**Disposal Pending**:
The recorded state after a day file has been published under its final name and its authorized Original Clips are still waiting to reach the recycle bin because one was open, changed or the bin refused it. The durable promotion ledger keeps the exact authorized identities; a later run retries only that disposal and never republishes, rewrites the note or recycles a late or replaced Original. While pending, the old result is held in place and reported.

_Avoid_: Partial publish, cleanup retry

**Recording Claim**:
The durable record tying an exact username and Clean Name to one Recording Day and Person Folder by physical identity, plus the first-Clip name reservation. It answers ownership across restarts and prevents later adoption of another person's folder; it is not proof that a writer is active now.

_Avoid_: Active lock, folder lease

**Active Recording Protection**:
The kernel-backed exclusion scope held while a recorder child can still write: shared day authority plus exclusive exact group and physical folder holds inherited by the child, and retained read-only input protection during a controlled finish. It answers "is a writer active now?" and keeps its holds after an unconfirmed stop. It is separate from a Recording Claim, and a cleanup must take its required scope before mutating protected paths.

_Avoid_: Claim check, file lock

**Managed Recording Root Enrollment**:
The positive, versioned machine-wide enrollment of one verified local exclusive recording root, stored outside the recording tree and bound to the root's physical identity, the control store's identity and the current writer protocol. An unenrolled, copied, remote, share-exposed or unverifiable root allows inspection only; writer admission requires a valid enrollment, held scopes recheck it, and invalidation drains cooperative operations before the enrollment is removed.

_Avoid_: Root marker, trusted folder

**Staged Group**:
One Cleanup Group built in private owned scratch by independent Clip and Unit work, with immutable proof of its sealed order, actual ordered copy partition (including nested joins), measurements and day-file checks. Publication binds that proof into a durable Proof Envelope before moving the day file to its final name; an unprovable or unmappable partition holds the staged artifact and every Original instead of guessing.

_Avoid_: Temp result, partial output

## Legacy sorting

**Held Appearance**:
A legacy sorter appearance that stays in place because a local conflict or uncertain check blocks its destination, such as a linked folder, an occupied target, or two planned names the destination treats as one. A held appearance is listed separately from eligible moves with its reason; it is never approved or moved by another appearance's approval, and a partial plan is never an all-clear.

_Avoid_: skipped appearance, failed move

**Approved Mapping**:
The saved record of the legacy sorter's approved appearance-to-day plan and each approved Clip's source location and physical identity, kept in a hidden file beside the output root before any move starts. After an interruption or partial run it keeps the original day for the Clips still remaining so a retry cannot re-date an overnight appearance, while still requiring fresh approval for new or changed work.

_Avoid_: move list, sort plan

