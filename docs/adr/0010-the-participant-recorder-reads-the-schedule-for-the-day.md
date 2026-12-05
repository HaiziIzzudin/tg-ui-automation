# The participant recorder reads the Schedule for the day, and for nothing else

_Contradicts ADR-0005 (List Recording is a separate program) on one point: its consequence "shares nothing else — no Schedule, no Recording Mode, no window work". The participant recorder now reads the Schedule file for one answer only — which **Recording Day** a Clip belongs to — and still reads nothing else from it. Everything else ADR-0005 decided stands._

_Contradicts ADR-0007 (the automator owns the List Recorder's lifetime) on one point: "no Schedule and no Recording Mode reaches it". The Schedule's Recording Day answer now reaches the helper, and a List Recording now lands one level further down, in a Person Folder inside a Day Folder. The automator's ownership, the separate process, and the separate settings are untouched._

_Contradicts ADR-0004 (recording lives inside the automator) on one point: "**long-living** records day and night and ignores `schedule.json` entirely". Long-living still ignores the Schedule for *when* recording runs, but the Schedule now names the day a Clip is filed under._

Every Clip now lands in a **Day Folder** named for its **Recording Day**, and a Recording Day is not the calendar date of the moment the Clip started: a Time Range that crosses midnight belongs to the day it began on, so a Clip starting at 01:30 inside a 22:00–06:00 range belongs to yesterday. Only the Schedule can answer that. The participant recorder writes Clips too, so it must ask the same question the automator's own recorder asks.

We decided the participant recorder reads the Schedule file for exactly one answer — the Recording Day of a start moment — and for nothing else:

- **When recording runs is still decided by the list alone.** A List Recording starts when the person appears on the Stream List and stops when they leave it or their stream dies; the Schedule plays no part in either moment. A Listed Person is recorded at 3 a.m. as happily as at noon, and no Recording Mode reaches the helper: it has none, and needs none.
- **Long-living still ignores the Schedule for when it records.** With or without a Schedule file it records day and night, through Suspend. The Schedule only names the day that day's Clips are filed under; the two questions — "may recording run now?" and "which day is this Clip?" — are asked separately.
- **The day is latched by the recorder, not by the Schedule reader.** The Schedule file is re-read on every poll, by design, so the user can edit it live. If the latch lived in the reader, every edit would move a Clip that is already open. Instead the recorder asks the question once, at an explicit start, and keeps the answer: the Day Folder and the Person Folder inside it are fixed for the life of that Clip. A reconnection reuses them. A Schedule edited mid-day applies from the next start; a Clip already open finishes where it began.
- **There is no switch at midnight.** A crossing Time Range keeps writing into yesterday's Day Folder after midnight, so yesterday's folder can still receive a Clip after today's exists. The folder changes at one moment only: a new start whose Recording Day differs from the one being written.

## Considered Options

- **Keep the Schedule away from the helper entirely, and file participant Clips by their calendar date** — rejected: a Clip starting after midnight in a crossing range would land in the wrong day's folder. That splits one person's evening across two days, makes two Merged Clips where one belongs, and hands the cleanup a day that is not the day the Schedule named.
- **Teach the helper the Allowed Period too, so List Recordings start and stop with the Schedule** — rejected: that is a new recording policy nobody asked for. People stream at all hours, the Stream List already says exactly who is streaming, and the Schedule is a rule about this machine's window and broadcast work. Making it a recording gate would silently drop the late-evening people it was never meant to touch.
- **Read the Schedule inside the recorder engine** — rejected: the engine deliberately imports no Schedule and never reads the clock, which is what lets the automator, the List Recorder, and the tests share it. The program that holds a Schedule supplies the answer as a plain rule; the engine only calls it at a start.
- **Latched inside the Schedule reader, which the Schedule file's live edits would drive** — rejected: the reader is rebuilt every few seconds on purpose. A latch there would close and reopen a Clip on an edit that changed nothing, which is precisely the mid-day move the day rule exists to prevent.
- **Read the Schedule once at launch and keep it forever** — rejected: editing the file while the program runs is the behaviour the automator already offers. A broken edit must also keep the last good Schedule rather than refusing to record, and a launch-time read gives no place to remember one.

## Consequences

- A participant Clip's name carries its **Recording Day**, not the calendar date of its own start, and the year is four digits: `[Clean Name]_YYYYMMDD_HHMMSS.mp4`. The folder follows the same day, so folder and name always agree.
- **Person Folders sit inside the Day Folder**, named by the Clean Name; screen Clips and nameless Clips sit at the Day Folder's top level. The Clips folder itself now holds Day Folders, not loose records.
- The helper shares three settings with the automator: the Clips folder, the Day Folder prefix, and the log level. It still ignores the Recording Mode and the stream address, and it still does no window or screen work.
- A missing Schedule file means the Recording Day is the plain calendar date. A broken edit keeps the last good Schedule and is logged; neither one ever refuses a recording. The file is the same one next to the automator.
- A helper started by hand reads the same Schedule file, so it answers the day correctly with no automator running.
- The Daily Cleanup can rely on a Day Folder holding one day's Clips, screen and participant together: the day rule is what makes one folder safe to clean as a unit, and a late Clip from a crossing range still lands in the folder it belongs to, which reopens that day for the cleanup.
- **A killed Clip must stay readable, and this is an invariant, not a preference.** The recorder hands `movflags=frag_keyframe+empty_moov` to the file writer through `-segment_format_options`, so a Clip force-killed mid-write still plays; a hard kill without those flags produces a file that cannot be opened. Dropping or moving those flags is a regression, not a style choice. The test that pins it is `tests/test_recorder.py::TestBuildFfmpegCommand::test_the_crash_safe_fragment_flags_are_pinned`; it checks the exact pair for both the automator's own recorder and a Listed Person's.
- A future reader may see the Schedule reaching two recorders and try to make the helper follow the Allowed Period "for consistency". It must not: the Schedule answers the day here, and only the day.
