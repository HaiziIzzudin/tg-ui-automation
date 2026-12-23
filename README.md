# Telegram Automator

A specialized Windows Python utility that keeps Telegram and a target secondary window correctly positioned, resized, and monitored — and keeps the screen resolution and rotation correct too.

## Features
- **Auto-Launch**: Automatically starts Telegram if it's not running.
- **Window Management**: Resizes Telegram to its fixed 800x600 working size and performs a click sequence at specific relative coordinates.
- **Quiet Clicks**: The click sequence leaves whichever window you are using in front. Windows refusing to switch focus is a plain note, not a failure, and a Click Target that another window covers is uncovered before its click (see "The click and the window" below).
- **Tray Recovery**: If Telegram is minimized to the tray (its window hidden), it is brought back on screen and sized again, so the clicks keep landing inside it.
- **Fork-Friendly Title**: The first Telegram window is found by the title in `.env`, so a community fork whose window carries another name works the same way.
- **Secondary Window Control**: Targets a second window (variable title) to move and resize it, or maximize it.
- **Persistent Monitoring**: Continuously checks if Telegram is running and runs the setup sequence again if it crashes or closes.
- **Click Retry Ladder**: If the secondary window disappears while Telegram is still running, the click sequence is retried up to a configurable limit before recovery.
- **Advanced Error Recovery**: If the retry ladder is exhausted or the secondary window is not found, the script kills Telegram and waits a configurable cooldown before retrying.
- **Screen Fix (optional enforcement)**: Checks the screen resolution and rotation every cycle and fixes them automatically — the screen is turned to Rotation 0 (horizontal) first, the resolution is set there, then the screen is turned to the configured rotation (via `rotate-screen` and the bundled `SetResolution.exe`). One switch, `SCREEN_FIX_ENABLED`, turns the whole of it off (see "Screen Fix" below).
- **Dry Run (`--dry-run`)**: Rehearsal mode — everything runs for real up to the second click, then the program stops itself with a summary; the third click and all secondary-window work are skipped.
- **Display Scaling Compensation**: All configured sizes and coordinates are measured in 100% scaling pixels and converted to real pixels at runtime (see "About pixel targeting").
- **Secure Configuration**: Uses a `.env` file for sensitive window titles and all tunable settings.
- **Time Ranges (Schedule)**: Optionally limit when Telegram runs to day/time ranges defined in a `schedule.json` file (see "Schedule" below).
- **Stream Recording (optional)**: Records a live stream straight to disk while the automator runs — plus around the clock for the "long-living" mode or only during the schedule's hours (see "Recording" below).
- **Daily Folders and Cleanup (optional)**: Every recording lands in a folder named for its day, and an end-of-day program closes that day's files, turns each person's Clips into one uniform file at the top of the day's folder, and reports what it did (see "Daily Cleanup" below).
- **Legacy Archive Sorting (optional)**: A review-first standalone tool files old participant recordings into appearance-day folders using filename timing only, with safe preview, approval, and recycling of emptied person folders (see "Daily Cleanup" below).
- **Broadcasting (optional)**: Sends this whole screen live through OBS Studio, starting and stopping the stream itself and following the Schedule (see "Broadcasting" below).

## Prerequisites
- Windows OS
- Python 3.x
- `pip`
- The bundled `SetResolution.exe` (included in the repository)

## Installation
1. Clone or download this repository.
2. Install the required Python packages:
   ```bash
   pip install -r requirements.txt
   ```
   This includes `send2trash`, which the Daily Cleanup uses to send Originals to the recycle bin.
3. Create a `.env` file in the root directory (copy `example.env` as a starting point):
   ```env
   SECOND_WINDOW_TITLE=YourTargetWindowTitle
   ```

## Android Termux (manual Daily Cleanup only)

This is a separate setup outside the Windows installation above. A native Termux phone runs only manual Daily Cleanup through its own allowlisted bundle; it does not use `requirements.txt`, `.env`, Windows tools, recording, OBS, or scheduling. Follow the separate Termux operator guide at [termux/README.md](termux/README.md). The Windows setup below is unchanged.

## Usage
Run the script using Python:
```bash
python main.py
```
The script will run in the console and log its activity to `telegram_monitor.log`.

Two optional flags sit beside it: `python main.py --dry-run` for a rehearsal, and `python main.py --check-obs` to report whether this computer is ready to broadcast, without going live. Two more programs sit beside it: `record_streams.py` (the List Recorder) and `daily_cleanup.py` (the Daily Cleanup), each described below.

Run the tests with:
```bash
pytest
```

## Dry run (`--dry-run`)
A rehearsal mode to watch the automator work without the second-window part:

```bash
python main.py --dry-run
```

- The Screen Fix runs for real, unless `SCREEN_FIX_ENABLED` is off — the same turn-to-horizontal, set-size, turn-back correction as a normal run.
- If Telegram is already running it is closed first, then launched fresh, resized, and the first two clicks of the Click Sequence are performed for real.
- The third click is skipped on purpose — it is the click that opens the secondary window — and no secondary-window work, click retry, or recovery ever runs.
- When the rehearsal finishes the program stops itself with a summary; Telegram is left open for inspection.
- Outside the allowed hours nothing is rehearsed and the program stops with a message. (It behaves exactly like a normal run there: any running Telegram is closed.)

## Screen Fix

**What it is.** The Screen Fix is the per-cycle guard that keeps this machine's screen at `SCREEN_RESOLUTION` and `SCREEN_ROTATION`, and puts your own screen settings back when the run ends. It is on by default, so a setup that never touches the setting behaves exactly as before.

**Every cycle.** The Screen Fix reads the screen's Rotation and size. When both already match the settings it changes nothing and says nothing above debug level. When either is off it corrects the screen with three moves in a fixed order:

1. turn the screen to Rotation 0 (horizontal) and check it;
2. set the configured size there — and only when the size is not already right once the screen is horizontal;
3. turn the screen to the configured Rotation and check it.

The order is not negotiable: a sideways screen offers no horizontal mode, so a size set while the screen is sideways can never match, and the resolution tool's own orientation option is broken. The rotation library does the turning; the resolution tool only ever sets a size.

Each move gets at most two attempts, each checked by reading the screen back. A failed first turn ends the fix for that cycle — the size is never set on a screen that is not verified horizontal. A failed size move never blocks the final turn, so the screen always finishes at the configured Rotation when the turns work. Whatever is still wrong is retried on the next cycle.

**The size move never asks for a size blind.** After the turn to Rotation 0 is checked, the size is read from Windows. When it already equals the configured width and height, the resolution tool is not run at all and the refresh rate the screen holds is left exactly as it is — on the way in as well as on the way out, so putting the launch size back can no longer drop the refresh rate. Otherwise the tool's full mode list is read once, and the choice comes from what that list offers: only rows with the configured width and height and no rotation marker take part, 32-bit rows win, and among equals the highest refresh rate wins. If the list offers no such row, nothing is set this cycle, one warning names the display, and the final turn still runs. Otherwise the tool is asked once for exactly that mode — width, height, refresh rate and bit depth as read, with no orientation flag. Its answer is judged by its words, never by its exit code (the tool exits `0` whether it worked or not), and the settled size is read back from Windows. A refusal, an unreadable answer or a disagreeing read-back gets one more attempt; a second failure ends the size move for the cycle and the next cycle retries. The refresh rate is never corrected, only preserved.

**The switch.** `SCREEN_FIX_ENABLED` is the one setting. It is on by default, and off means the automator leaves the screen alone completely: it does not check the screen each cycle, it does not read the screen's Launch Arrangement at startup, and it does not put anything back when the run ends. Everything else — the allowed hours, Telegram, the windows and clicks, recording, broadcasting, the List Recorder — behaves the same either way. It is read once at startup and is not re-read, like every other switch.

At startup the automator prints exactly one line about the switch, in place of the line that used to report your screen settings at launch:

```
Screen Fix switch: off. The screen is left exactly as it is: nothing is adjusted, and nothing is put back when this run ends.
```

```
Screen Fix switch: on. The screen is enforced at 1920x1080 with Rotation 0 deg, and put back the way it was found when this run ends.
```

The two numbers come from `SCREEN_RESOLUTION` and `SCREEN_ROTATION`. With the switch on, a second line reports what the screen was at launch. With the switch off, that line never appears, because nothing was read.

**What an unmanaged screen means.** With the switch off, the screen is unmanaged: nothing corrects it per cycle and nothing puts it back. The rest of the run still has to work on it, and this is exactly what each part does.

- **What is left running.** Nothing else changes: the allowed hours, Telegram, the click sequence and click retry, the secondary window, recording, broadcasting and the List Recorder all behave exactly as they do with the switch on. The automator looks at the screen once, at startup, and only to say whether it already matches the settings. No other part of the run asks the screen about anything.
- **The secondary window's clamp.** After the click sequence the secondary window is moved to `SECOND_WINDOW_POS` and sized to `SECOND_WINDOW_SIZE`, but never larger than the screen in front of it: a requested width or height bigger than the screen's is cut down to the screen's, with one warning naming both pairs. The screen measured there is the screen as Windows reports it at that moment, already in the shape it is really in — rotation included — so the clamp needs no setting to decide anything, and it works the same with the switch on or off, at any rotation. A setup at rotation 90 or 270 therefore stops being allowed to push that window past the screen's edge; every other setup sees exactly what it saw before. The clamp only ever makes a window smaller, never raises, and never touches the screen.
- **The clicks do not depend on the screen.** Every click target is an offset from the Telegram window's top-left corner, and that window is put back at its fixed 800x600 size before every click run, whichever way the switch points. The clicks land in the same places on any screen at any rotation.
- **Nothing else looks at the screen.** Recording, the List Recorder, the Daily Cleanup and the schedule never ask about the screen's size or rotation. The one visible consequence outside the windows is the outgoing broadcast picture, described in "Broadcasting" below.

With the switch off the automator reads the screen once at startup and compares it with `SCREEN_RESOLUTION` and `SCREEN_ROTATION` (width and height swapped when `SCREEN_ROTATION` is 90 or 270, exactly as the fix compares them). When the screen already matches, the log says nothing beyond the switch's own line. When it does not, one line names both — once per run, never in a cycle, and never at all when the reading itself fails:

```
Screen Fix switch: off. This screen is 1200x1920 at Rotation 90 deg; the settings say 1920x1200 at Rotation 0 deg. The screen is left as it is.
```

With the switch on that line is never printed: the fix corrects the screen instead and reports a mismatch with its own warning.

## Schedule (`schedule.json`)
The automator normally runs 24/7. Optionally, place a `schedule.json` file next to the app to restrict when Telegram runs. If the file is **absent**, the automator behaves exactly as always (24/7).

The automator itself is the time keeper - it never exits on its own. Outside the allowed time ranges it stops Telegram (the secondary window closes with it), then quietly waits and starts Telegram again by itself when the next time range begins. Only you stop the automator (Ctrl+C). While suspended, it also stops enforcing resolution and rotation - the machine is fully yours.

**Your screen comes back when you stop it.** At start the automator reads your screen's rotation and size, before it changes anything. When the run ends (Ctrl+C, or a dry run finishing), it puts exactly that back - so the machine is left as you found it. That promise belongs to the Screen Fix, so it holds with `SCREEN_FIX_ENABLED` on, which is the default; with the switch off nothing is read and nothing is put back (see "Screen Fix" above).

Format: day keys mapped to a list of time ranges. Day keys are day names (`mon`…`sun`, case-insensitive), day spans (`mon-fri`, may wrap the week, e.g. `sat-mon`), or `all` (every day). Ranges are `HH:MM-HH:MM`, optionally with seconds (`HH:MM:SS-HH:MM:SS`); both ends of one range must use the same precision. Ranges may cross midnight — the part after midnight belongs to the day the range started on. The range start counts as inside, the end counts as outside. Overlapping ranges simply add up.

Example:

```json
{
  "mon-fri": ["08:00-17:00"],
  "sat":     ["10:00-12:30", "13:30-18:00"],
  "all":     ["22:00-02:00"]
}
```

Notes:
- Times use your computer's own local clock. There is no time-zone setting.
- Edit the file at any time - it is re-read on every monitor cycle (a few seconds), so the change applies without restarting the program.
- A broken file (bad day name, bad time, start equal to end, empty list, empty or non-object content) stops the automator at startup with a clear error. While running, a broken edit keeps the last working schedule and logs the problem loudly.
- Deliberately skipping the full setup near the end of a range: when Telegram isn't already running and the range ends within the launch window (about 7 seconds), the automator waits instead of launching Telegram just to close it seconds later.
- The schedule also names the **Recording Day** a recorded file belongs to, which is not always the calendar date: a file that starts after midnight inside a range that began yesterday belongs to yesterday, and lands in yesterday's Day Folder.
- Use `example.schedule.json` as a starting point.

## Recording (optional)
The automator can record a live stream to disk while it looks after the windows. Recording runs on the same computer as the automator and is independent of Telegram and the target window: recovery, click retry, shutdown, and the Screen Fix never interrupt it. One stream address; the files land in a Day Folder inside one save folder (see "Daily Cleanup" below for the folder layout).

One setting picks the mode. There are two modes plus off:

| `RECORD_MODE` | What it does |
|---|---|
| `off` (default) | Never records. |
| `long-living` | Records day and night — including outside the allowed hours and while the automator is suspended. The schedule never decides *when* it runs; it still names the day each file is filed under when a schedule file exists. |
| `follow-schedule` | Records only during the allowed hours in `schedule.json` (with no schedule file, everything is allowed, so it records 24/7). It closes the current file when a period ends and starts a fresh one when the next period begins. |

The settings (all optional, see `example.env`):

| Variable | Default | Description |
|---|---|---|
| `RECORD_MODE` | `off` | `off`, `long-living`, or `follow-schedule`. Anything else warns and falls back to `off`. |
| `RECORD_LIST_ENABLED` | `false` | The List Recorder Switch. On, the automator starts and watches the List Recorder (see "List Recording" below); off, it never looks for, adopts, starts, or stops one. Accepts `true/false`, `1/0`, `yes/no`, `on/off`, any case. |
| `RECORD_STREAM_URL` | *(empty)* | The stream address to record. Empty means recording cannot start. |
| `RECORDINGS_DIR` | the `Recordings` folder next to the program | Folder holding the Day Folders. **Must be an absolute path** — a drive path like `D:\Recordings` or a UNC path like `\\server\share\clips`. A relative or empty value warns and falls back to the default. Created when missing. |
| `FOLDER_PREFIX` | *(empty)* | The lead on a Day Folder's name, so a day becomes `<FOLDER_PREFIX>-<YYYYMMDD>`. An empty or absent line means the folder is named by its date alone, with no leading dash, and never warns. Read once at startup: editing it mid-run is not picked up, and Clips already written stay where they are. The List Recorder reads the same setting. |
| `RECORD_CLIP_SECONDS` | `7200` | Length of one recorded file, in seconds. |
| `RECORD_RECONNECT_SECONDS` | `5` | Wait after the recorder stops unexpectedly before it reconnects. |
| `RECORD_FFMPEG_PATH` | `ffmpeg` | The recorder program. A bare name is looked up on the system path; a full path is used as given. |
| `RECORD_DISK_WARN_GB` | `10` | Free space, in gigabytes, below which a warning is logged once per crossing. |
| `RECORD_DISK_STOP_GB` | `2` | Free space, in gigabytes, below which recording stops. Must be below the warning level. |
| `IGNORE_DISK_CONSTRAINTS` | `false` | When `true`, every free-space guard is bypassed: the automator and the List Recorder never stop for low space, and the Daily Cleanup never refuses or stops for its room and floor checks. Accepts `true/false`, `1/0`, `yes/no`, `on/off`, any case. Anything else warns and falls back to `false`. Use with care: the drive can fill completely. |
| `CLEANUP_TIME` | `04:00` | Clock time, written `HH:MM`, at which the Daily Cleanup is handed the day that just ended, under Long-living and with no schedule file. Fires once per day and only when that day's Day Folder exists. Anything that is not a real clock time warns and falls back to `04:00`. |
| `CLEANUP_EMPTY_CLIPS` | `drop` | What the Daily Cleanup does with a Clip that holds nothing that was ever recorded: a picture that is black and never changes, over silence. `drop` leaves it out of the day file and sends its file to the recycle bin with the day's other Clips; `keep` is what every earlier version did and rides it into the day file. Anything else warns and falls back to `drop`. |
| `CLEANUP_PICTURELESS_DAY_FILE` | `black` | What the Daily Cleanup delivers for a day whose Clips hold no picture at all, such as live voice recorded with no picture track. `black` builds a black picture of the same length under the real sound, in the day's own box and rate, so the day file always exists and always has pictures. `sound-only` delivers that day as an MP4 with sound and no picture track, inventing nothing. A day that holds any real picture is unaffected either way. Anything else warns and falls back to `black`. |
| `CLEANUP_THIN_DAYS` | `keep-going` | What the Daily Cleanup does with a thin day: its recording could only be kept in part, and the part kept is less than half of what was recorded. `keep-going` builds the day from whatever was kept, says how much of the recording that is, and finishes the day; `refuse-thin` is what every earlier version did and leaves such a day unwritten and unfinished. Anything else warns and falls back to `keep-going`. |
| `CLEANUP_STRAY_DAY_FILE` | `adopt` | What the Daily Cleanup does with a day file sitting at the top of its Day Folder that the day note does not name — the crash between the file's move and its record. `adopt` proves it against the Clips still in the person's folder (its name is exactly the name that day would write, its picture count is the sum of theirs, its length is their pictures' length, its sound ends with their pictures) and records it in this same run; a file that fails any of the four is left exactly as found and named. `park-and-rebuild` moves it aside as the cleanup's own scratch and builds the day again from the Original Clips. Anything else warns and falls back to `adopt`. |
| `CLEANUP_LEFTOVER_ORIGINALS` | `finish` | What the Daily Cleanup does with the Clips a crash left in a person's folder after the day note recorded the day file. `finish` proves them against the day file already at the top (their picture count adds up to its count, their pictures' length is its length, its sound ends with their pictures) and, when they agree, sends them to the recycle bin with the emptied folder in that same run; a second batch of Clips, or any other mismatch, is left exactly where it is and named in the note. `report-only` is what every earlier version did: report that the day file is already at the top and touch nothing. Anything else warns and falls back to `finish`. |
| `CLEANUP_GATE` | `count` | Which rule answers the Processing Gate, the question whether the Daily Cleanup's processing may begin now and may keep going. `count` is the Count rule: the processing begins or resumes only while fewer recordings are running than `CLEANUP_GATE_COUNT` allows. `schedule` is the Schedule rule: the processing runs only while the clock is outside every Allowed Period, and with no Schedule file the clock reads as always inside one, so it always holds. `off` turns the gate off — nothing holds and the processing runs unguarded, as every earlier version did. Anything else warns and falls back to `count`. |
| `CLEANUP_GATE_COUNT` | `2` (**provisional**) | The Count rule's threshold: the processing begins or resumes only while fewer recordings than this are running. Every recorder child of both kinds counts — the participants' List Recordings and the automator's own screen recording — and the cleanup's own work never counts. `0` means never begin. This default is provisional: a stand-in until the real crash picture is known. Anything else warns and falls back to `2`. |
| `CLEANUP_GATE_SETTLE_SECONDS` | `30` | The settling stretch: how long the rule must say light, with no hostile or unreadable reading, before the processing begins or resumes. `0` begins or resumes the moment the rule says light. Anything else warns and falls back to `30`. |
| `CLEANUP_GATE_POLL_SECONDS` | `30` | How often the gate re-reads its facts, both while the cleanup holds and while it works. Must be `1` or more. Anything else warns and falls back to `30`. |
| `LONGEST_SIDE` | `1280` | The long edge of every picture the cleanup encodes. A wide day is written `LONGEST_SIDE`×`SHORTEST_SIDE`; a portrait day is reversed; a square day uses `LONGEST_SIDE` for both sides. Must be a positive even number; anything else warns and falls back to `1280`. |
| `SHORTEST_SIDE` | `720` | The short edge of every picture the cleanup encodes. Must be a positive even number; anything else warns and falls back to `720`. If it is larger than `LONGEST_SIDE`, the two are swapped with a warning. |
| `VIDEO_BITRATE` | *(encoder’s own)* | Average video bitrate target for the encoded day file, e.g. `800k`, `1500k`, `4M`. Left unset, Intel/AMD hardware encoders aim at 80% of the ceiling (`800k` at default) and NVIDIA stays quality-based. Invalid values warn and leave the encoder’s own default. |
| `VIDEO_MAXRATE` | `1000k` | Maximum video bitrate ceiling, with a buffer of twice its value. Accepts the same number and `k/M/G` form. Invalid values warn and fall back to `1000k`. If `VIDEO_BITRATE` is above it, the ceiling is raised to match with a warning. When either bitrate setting is set, processor encoders also obey the ceiling; an explicit `VIDEO_BITRATE` replaces their quality setting with that target. |
| `LOG_LEVEL` | `INFO` | How much is written to the log: `DEBUG`, `INFO`, `WARNING`, or `ERROR` (case-insensitive). Anything else warns and falls back to `INFO`. Set `DEBUG` to see the recorder's own words. |

**Where recordings land.** Each recorded file covers one stretch of the stream and is named by the moment it started, e.g. `20261019_140000.mp4`. It goes into the Day Folder of the day it belongs to, e.g. `D:\Recordings\Clips-20261019\20261019_140000.mp4`, where `Clips` is `FOLDER_PREFIX` and the date is the Recording Day — not always the calendar date the file started, when a Time Range crosses midnight.

**Where it starts.** Before recording begins — on the first start and on every reconnection — the automator looks at the stream's playlist and finds the newest segment that really exists, then tells the recorder to begin just behind it. This matters because the playlist advertises far more history than the server keeps, so the older entries answer "not found". If the stream cannot be read in time, recording still starts, using a safe default position, and says so in the log.

The log names the file currently being written, once each time a new one starts. The recorder's own words are read quietly in the background: the useful few lines (the stream it opened, its details, the output it created, and its ready line) are written at normal level, everything else — the per-segment chatter — only when `LOG_LEVEL` is `DEBUG`. If the recorder stops on its own, its last twenty lines are logged as a warning so the failure explains itself. A normal stop never dumps those lines.

**Recording never stops the window job.** A missing recorder program, a wrong or empty stream address, or a failed start is only logged loudly and retried; the automator keeps running. If the disk gets critically low the automator warns, stops recording so the disk never fills, and starts again once space is back — it never deletes a file.

The dry run (`--dry-run`) never records: a rehearsal is window work only.

**The day changes folder without a new start.** Under Long-living the recorder never stops, so the automator asks it every cycle whether a new Recording Day has begun. Only when it has does the recorder close the open Clip and open a fresh one in the new Day Folder; on the same day nothing is touched, so a pending reconnection is never bypassed. Under Follow-schedule the period end already stops the recorder and the next period starts a fresh Clip, and the same check is safe there too.

**The Daily Cleanup.** When a Recording Day's recording is over, the automator hands that one Day Folder to `daily_cleanup.py` as a child process and never waits on it. Under Follow-schedule that moment is the clock leaving the day's last Time Range; under Long-living, and with no schedule file, it is the clock reaching `CLEANUP_TIME` (`04:00` by default). One automatic run covers exactly one day: nothing sweeps an older unfinished day, and a failed automatic run is never retried — one log line, and the hand run is the only recovery. A day with no Day Folder starts nothing. On Ctrl+C the cleanup is stopped the same way the List Recorder is.

The old `ffmpeg_cmd.ps1` PowerShell script stays in the repository as a manual backup only. It is not supported and is not used by the automator.

## Daily Cleanup (optional)

Every recording lands in a **Day Folder** named for its day — `<FOLDER_PREFIX>-<YYYYMMDD>`, or just the date when the prefix is empty. Inside it, the screen recording's files sit at the top level, each listed person's files sit in a folder of their own named after them while that person's day is still open, and a note called `cleanup-day.txt` records what the cleanup has handled. When a person's day is finished, that day's one file is moved to the top of the Day Folder, beside the screen files, and the emptied folder goes to the recycle bin. The day a file belongs to comes from `schedule.json` when the file started inside a Time Range that began the day before: a Clip at 01:30 in a 22:00–06:00 range belongs to yesterday's folder.

The automator hands one finished day to `daily_cleanup.py` and never waits on it (see "Recording" above for when that happens). The same program also runs by hand, with no automator, no Schedule and no other settings than the few listed below.

**Usernames are exact.** A person's spelling is kept letter for letter, and a difference only in capital or lowercase letters is a different person. Cleanup takes a Person Folder's own spelling as that day's name. A named Clip inside it must start with that exact spelling; a mismatch — including a case-only difference — is left where it is and named in the note, while matching Clips in the same folder can still finish. A day file at the top spelled differently, such as `Adam_20260105_001010.mp4` beside a lowercase `adam` folder, belongs to another spelling: it never marks this folder finished and is never adopted, moved aside or allowed to block a free exact name. When the exact finished name is already occupied — including by a different-case entry on a case-insensitive disk — both that entry and the Original Clips stay untouched and the exact conflict is reported; cleanup never overwrites, adopts, renames or invents a suffix. A note's finished line counts only with its exact spelling; old skipped or informational promotion lines do not finish a day. A disk that can hold both spellings as separate entries lets both people finish independently.

**The Processing Gate.** Before the cleanup touches a Clip, and again between one person and the next, it asks one question: may the processing begin now, and may it keep going? `CLEANUP_GATE` picks which rule answers. `count` (the default) is the Count rule: processing runs only while fewer recordings are running than the threshold allows. `schedule` is the Schedule rule: processing runs only while the clock is outside every Allowed Period, and with no Schedule file the clock reads as always inside one, so it always holds. `off` turns the gate off and lets the processing run unguarded, as every earlier version did. When the answer turns hostile while a person's Current Day File is in hand, that person's whole day is finished first — never cut — and only then does the processing hold; when the answer turns light again, the processing waits until the rule has stayed light for a settling stretch (`CLEANUP_GATE_SETTLE_SECONDS`, 30 seconds by default) before it begins or resumes. A hold only ever waits — it never gives a day up, and the hand run stays the only recovery; to force the work past a gate that is wrong, set `CLEANUP_GATE=off` for that run.

### Running it by hand

**1. Install once.** From the project folder, in PowerShell:

```powershell
.\venv\Scripts\python.exe -m pip install -r requirements.txt
```

The cleanup needs `send2trash` (it sends Originals to the recycle bin), `ffmpeg` somewhere on the PATH, and the bundled `tools\untrunc\` folder, the small program that rebuilds a broken picture index. If you already ran `pip install -r requirements.txt` for the automator, the first two are done, and the third is part of this repository.

**2. Find the Day Folder.** It sits inside your `RECORDINGS_DIR` and is named after the day, for example:

```
D:\Videos\Recordings-20261201\
    Clips-20260105\              <- the Day Folder
        cleanup-day.txt
        Anna\
        Bob\
        20260105_231500.mp4      <- the screen recording's own files
```

A day that is already finished looks different: `Anna_20260105_231500.mp4` sits there at the top with the screen files, beside each other person's own day file (its clock part is that person's first start time), and the folders are gone — in the recycle bin, not deleted.

The name must end in eight digits — the day being cleaned. That name is the only thing you point the program at; it reads everything else from the folder itself.

**3. Ask first, change nothing** (optional but recommended the first time):

```powershell
.\venv\Scripts\python.exe daily_cleanup.py --check-cleanup "D:\Videos\Recordings-20261201\Clips-20260105"
```

It reports the recording tool, the index-rebuild program, the recycle helper, and whether the folder accepts a file. The index-rebuild line is one of two answers — `Index rebuild tool: ready. It rebuilt a test Clip from its test reference.` or a `not ready` line naming the path or the setting to fix — because a real short job is run, never a version check. Without the folder it still checks the rest. `--check` is the short form. This never changes anything.

**4. Clean the day:**

```powershell
.\venv\Scripts\python.exe daily_cleanup.py "D:\Videos\Recordings-20261201\Clips-20260105"
```

Leave it running; a long day takes a while. It prints its progress and ends with a summary. The same summary is kept in `cleanup-day.txt` inside the folder.

**Choose the encoder (optional).** Add `--encoder NAME` to pin exactly one video encoder instead of letting the cleanup pick the first working rung. Valid names are `hevc_nvenc`, `hevc_qsv`, `hevc_amf`, `libx265`, `h264_nvenc`, `h264_qsv`, `h264_amf`, and `libx264`. The named encoder is tried on its own: if it is unknown the command ends with code `2`; if it cannot encode on this machine the run stops with code `1` before touching a Clip, and never falls back to another encoder. Put the switch before or after the folder; with `--check-cleanup` it asks whether that one encoder works.

```powershell
.\venv\Scripts\python.exe daily_cleanup.py --encoder libx264 "D:\Videos\Recordings-20261201\Clips-20260105"
.\venv\Scripts\python.exe daily_cleanup.py --check-cleanup --encoder hevc_nvenc "D:\Videos\Recordings-20261201\Clips-20260105"
```

If you are not in the project folder, use the full path to the program, or `cd` there first. `python` works too when the virtual environment is active.

**5. Catching up on several days.** The automatic run never sweeps, so after a failure you clean each day yourself. Run the command once per Day Folder, oldest first:

```powershell
.\venv\Scripts\python.exe daily_cleanup.py "D:\Videos\Recordings-20261201\Clips-20260104"
.\venv\Scripts\python.exe daily_cleanup.py "D:\Videos\Recordings-20261201\Clips-20260105"
```

Re-running a day that already finished is safe and cheap: the note says what was already handled, and those files are skipped rather than processed twice.

### What the run tells you

The last line is the pass-or-fail sentence, identical to the one written in the note. The program's own ending code is the machine-readable version:

| Ending code | Meaning |
| --- | --- |
| `0` | The day is complete. |
| `1` | Stopped or refused — nothing more will happen until you run it again. A requested encoder that cannot encode also ends here, before any Clip is touched. |
| `2` | Bad input: not a folder, a folder whose name carries no day, or an unknown `--encoder` name. |

In PowerShell you can read it with `$LASTEXITCODE` straight after the command.

A stopped run always says why, and always leaves the note without its complete line. Only a machine that stopped working asks you to run the cleanup again: a person still recording past the two-hour wait, not enough disk room, a tool run that fell silent and was stopped, or the index-rebuild program that cannot be started. Fix the cause, then run the same command again; such a fault may be retried as often as it takes, and the note says as much. A Clip nothing could be read from, and a build that failed its own checks, are not machine faults: they are a verdict, written in that run, and their line states the fact without asking for another run.

**What it does to one day.** Every Clip is closed properly. Before anything is written, the run looks over that person's Clips and fixes the day's one **Day Box**: wide 1280×720 when every picture is wide, portrait 720×1280 when every picture stands taller than it is wide, and square 1280×1280 when the day mixes the two or holds a picture whose shape cannot be read. A person with several Clips gets them re-encoded into that box — a day of one format is stretched to fill it corner to corner (the whole picture stays on screen, but people can look wider or narrower), while a mixed day, or a day with an unreadable shape, is fitted at its true proportions with black bars — and joined into exactly one file for the day, 30 pictures a second with AAC stereo sound, named `<name>_<YYYYMMDD>_<HHMMSS>.mp4` with the day's first start time. A person with a single Clip follows the same rule: its picture is copied untouched only when it is already exactly the Day Box, and is rebuilt into the Day Box like any other Clip's otherwise. The picture is H.265 first (the encoder's own default profile and colours), falling back to H.264 only when no H.265 encoder works on that machine; a picture copied untouched keeps the recorder's own H.264. One day file is always wholly one picture codec, written by one encoder in one run — never a mixture, and not every day file is H.265. A Clip that will not open is repaired first, not refused: its picture index is rebuilt from a healthy Clip of the same day where one exists, and where it does not, only the part that can still be read is kept and the note says what was dropped. Whatever it had to repair, the day ends the same way — the one file is moved out of the person's folder to the **top of the Day Folder**, opened and decoded again where it now sits, named in the day note, and only then do the Originals and the emptied folder go to the Windows **recycle bin**. A folder that still holds a file — an Original that would not recycle, a Clip that could not be read, a file that fits no recording's name — stays where it is and is named in the note.

**H.265 day files need one Windows piece to be watched.** Without Microsoft's **HEVC Video Extension**, Explorer shows no thumbnail for an H.265 day file and the built-in players will not open it; other players open it as usual, and the file never needs changing. A day file written by the H.264 fallback, or copied untouched, is H.264 as every earlier day file was.

**A Clip with real sound and no picture is rescued.** Some Clips record live voice with no picture track at all, or with a picture that never produced a frame. Its sound is real, so nothing is thrown away: the day file gets a black picture of the same length, in the day's own box and rate, and the sound is kept under it. The day note names the Clip once ("no picture was ever recorded in this Clip, so the day file carries a black picture in its place"), and the black picture counts in the day file's own accounting like any other picture. The same rescue is the last step before any drop: a Clip whose picture cannot be kept at all but whose sound really decodes becomes a black unit rather than being lost, so a lost Clip means one thing only — nothing in it was ever recorded or could be read. A Clip holding no picture and no real sound is not rescued; it is the empty Clip below. `CLEANUP_PICTURELESS_DAY_FILE=sound-only` delivers a day whose Clips hold no picture at all as an MP4 with sound and no picture track instead, inventing nothing; a mixed day is unaffected either way.

**A Clip that holds nothing is left out, and said once.** Some Clips record nothing at all: a picture that is black and never changes, over silence (the recorder writes one during a reconnection storm). Such a Clip is not damaged and it is not missing anything, so it is never repaired. The run measures the whole Clip, leaves it out of the day file, names it once in the day note ("nothing was ever recorded in this Clip, so it was left out, and nothing is missing because of it"), and sends its file to the recycle bin with the day's other Clips, so that person's folder can still end empty. Its length is never counted as missing: nothing was ever there. A Clip holding any real picture or any real sound is never treated this way — a real Clip's black tail or quiet stretch stays in the day file, because the day file is the day's recording. This is what `CLEANUP_EMPTY_CLIPS=keep` turns off, putting such Clips back into the day file as every earlier version did.

**One run finishes the day.** A run does the whole day in one go: it repairs what needs repairing, writes and checks the day file, moves it to the top of the Day Folder, records it, recycles the Originals and disposes of the emptied folder. Nothing waits for a second run. A verdict about a Clip's bytes is final in the run that reaches it: a Clip holding nothing, and a Clip nothing could be read from, are named in the note right then and are never worked again. The endings that leave a person exactly as found and ask you to run the cleanup again are machine faults — the tool gone, a tool run that fell silent, the disk below its floor, a Clip still being written. A day whose build or checks failed also stays unfinished, but its own line states the fact and asks for nothing.

**A day with nothing to build is settled, not failed.** Sometimes every Clip in a person's day holds nothing that was ever recorded, or nothing in any of them can be read. There is then no day file to build, and building an empty one would be a lie. The run says so in one plain line — no day file can be built, and the Originals are kept exactly where they lie — counts the person as finished, names the day as settled in the summary, and never asks you to run the cleanup again. The Clips stay in their folder, named in the note, for you to delete or keep as you like.

**A short day is still the day.** When only part of a day's recording could be kept, the day is built from that part and the note says how much is missing; the run also says how much of the recording it kept. `CLEANUP_THIN_DAYS=refuse-thin` brings back the older rule that left such a day unwritten when less than half of it survived.

**Nothing is ever destroyed.** Nothing leaves a person's folder until the day file has passed every check and is proved again at its new home: the file is written under a temporary name, decoded and compared with the Clips that went into it, then moved (not copied) to the top of the Day Folder, opened and decoded a second time with the same numbers, and recorded in the day note. Only after that do the Originals go to the bin one by one, and last the folder itself — sent only when nothing is left inside it. A failure at any step before that leaves every Original whole in the folder and reports the day unfinished; a file that failed after the move goes back inside the folder under the temporary name, where the next run clears it. The one hard deletion is the cleanup's own scratch. If a single Original cannot be recycled, the day's file keeps its name, the folder stays, and the report names the file that stayed behind.

**A day file that got there but was not recorded is proved, not blocked.** If the program stopped between moving a day file to the top and writing its line in the day note, the next run finds a file at the top the note does not name. It proves that file instead of asking you to move it: the name must be exactly the name that day would write, and the file must hold the Clips' picture count, their pictures' length, and sound ending with those pictures, with a Clip that holds nothing left out and a Clip with no picture counted as the black picture the day carries in its place. A file that passes is recorded as that day's file, its Originals go to the recycle bin and the emptied folder follows — all in the same run. A file that fails any step is left exactly as found and named, and the note says which file and why. A differently cased file is another spelling's file and is never proved as this day's result. `CLEANUP_STRAY_DAY_FILE=park-and-rebuild` moves such a file aside as the cleanup's own scratch and builds the day again from the Originals instead.

**Originals left after the record are finished off.** The other crash window is the opposite one: the day file is at the top and recorded, but the program stopped before the Originals reached the bin. The next run proves the Clips still in the folder against that recorded day file, with the same three comparisons: their picture count adds up to its count, their pictures' length is its length, and its sound ends with their pictures. When they agree, the Clips go to the recycle bin and the emptied folder follows — in that same run. A second batch of Clips, or any other mismatch, cannot add up to a day file that is already finished, so it is left exactly where it is and named in the note, as before. The day file itself is never written, moved, renamed or deleted, and nothing the proof did not cover is ever recycled. A historical recovery record can dispose of only the exact Originals it names and proves by physical identity and content; a case-only match, similar start time, suffix or equal size alone proves nothing, and any disputed Original stays in place. `CLEANUP_LEFTOVER_ORIGINALS=report-only` restores the old behaviour: the run reports that the day file is already at the top and touches nothing.

**A historical recovery record, when one is needed.** Normal cleanup never needs this file and never writes it. It is for the rare old case where you have separately verified which finished day file was built from which original Clips, and cleanup cannot see that from the folder alone — for example a finished day from an older version whose Clip name was spelled with different capitals or lowercase letters. The file is an ordinary file named `cleanup-recovery.json` at the top of the Day Folder, beside `cleanup-day.txt` and the finished files; it must not be a link or junction. It is UTF-8 JSON with this exact shape:

```json
{
  "version": 1,
  "receipts": [
    {
      "token": "unique-record-name",
      "person": "Alice",
      "final_relative": "Alice_20260105_231500.mp4",
      "record_kind": "MERGED",
      "final_identity": {
        "device": 12345,
        "inode": 67890,
        "size": 1234567,
        "mtime_ns": 1700000000000000000,
        "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
      },
      "originals": [
        {
          "relative_path": "Alice/alice_260105_232000.mp4",
          "device": 12345,
          "inode": 67891,
          "size": 234567,
          "mtime_ns": 1700000000000000000,
          "sha256": "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789"
        }
      ]
    }
  ]
}
```

Cleanup reads these fields and ignores any others:
- `version` must be `1`; `receipts` is a list, each item one record.
- `token`: text unique to that record.
- `person`: the exact Person Folder spelling, letter for letter (`Alice`, not `alice`).
- `final_relative`: the exact finished day file name at the top of the Day Folder, with no slashes; the day note must already record that exact name as `FIXED` or `MERGED` for this person.
- `record_kind`: `FIXED` or `MERGED`, matching that note line's kind.
- `final_identity`: `device`, `inode`, `size` and `mtime_ns` as whole numbers from the file's own filesystem details, and `sha256` as its full lowercase 64-character content hash. The file at that exact final name must still match all five values.
- `originals`: the specific Original Clips this result was verified to come from. Each `relative_path` is `Person/Clip.mp4` with forward slashes, the exact Person Folder spelling and the exact Clip file name inside that folder; its `device`, `inode`, `size`, `mtime_ns` and `sha256` follow the same rules. Each file must still match all of them on disk.

An Original may appear only once in the whole file; naming the same Original again makes that Original ambiguous and it is held. A malformed file or a changed file proves nothing: cleanup logs a warning, leaves the affected Originals in place, and never rewrites the record or any archive file. A record proves only the specific Originals it names; it never proves another Clip, another person or folder, a later batch, or a case-only match at the top of the Day Folder, and cleanup never adopts, renames or moves a file on its word.

To supply one, stop cleanup, confirm by hand that the finished day file really is the result built from those exact Originals, measure the files, and save the JSON as `cleanup-recovery.json` in that Day Folder, then run cleanup by hand as usual. This PowerShell command prints the identity fields for one file so you can paste them into the record:

```powershell
@'
import hashlib, json, os, sys
path = sys.argv[1]
info = os.stat(path)
with open(path, "rb") as handle:
    digest = hashlib.sha256(handle.read()).hexdigest()
print(json.dumps({
    "device": int(info.st_dev),
    "inode": int(info.st_ino),
    "size": int(info.st_size),
    "mtime_ns": int(info.st_mtime_ns),
    "sha256": digest,
}, indent=2))
'@ | .\venv\Scripts\python.exe - "D:\Videos\Recordings-20261201\Clips-20260105\Alice_20260105_231500.mp4"
```

**It never frees space.** Recycling does not empty the bin, so a cleaned day still costs its bytes twice until you empty it, and a merge needs room for the originals, the working copies, and the result. Empty the recycle bin yourself when space gets tight; the cleanup never does.

**It refuses a day it cannot afford.** Before touching anything it asks for twice the real size of that day's Clips and keeps the recording warning level clear, so recording always wins. A damaged Clip needs a second copy while it is repaired, so once the read-only look at a person's Clips has named the damaged ones, the same question is asked again with that extra room added: twice their Clips, plus the real size of exactly the Clips that will get a copy. That look writes nothing, so a refusal there costs nothing either. Not enough room means the day is left exactly as it was, reported, and finished later by hand once space is free, and the run stops there rather than filling the disk with the next person's work. If the disk fills during a run, it stops at once and removes only its own half-written file; people already finished stay finished.

**A person still recording is waited for, not interrupted.** A file whose size is still changing is never touched. The cleanup waits up to two hours for it to settle, then stops, reports, and leaves the day unfinished.

**Where to read it.** `cleanup.log` beside the program, rotating at 5 MB with 5 kept copies, mirrored to the console — and a short summary block kept forever inside the day's own note. An automatic failure is one log line only: nothing pops up, so a day that failed is found by reading the log or by its note having no complete line. The hand run prints the same summary and ends with a clear pass or fail.

It needs the `send2trash` package (`pip install send2trash`), a recording tool it finds the same way the List Recorder does (`STREAMS_FFMPEG_PATH`), and the index-rebuild program (`STREAMS_UNTRUNC_PATH`). That last one ships with the automator: the default is the `tools\untrunc\` folder beside the program, a bare name is looked up on the system path, a full path is used as given, and an empty or absent value means that default — never `off`, because every Clip has to be repairable. `--check-cleanup` reports any of them missing, and does not touch a single Clip. Given a Day Folder too, it also proves that folder accepts a file by creating one tiny file and removing it.

**Moving old recordings (one-off).** A separate program puts recordings written before Day Folders existed into the new layout. Point it at the whole old save folder:

```bash
python move_old_recordings.py "D:\Recordings"
```

Each file's day comes from the date in its name alone — no past Schedule is replayed, and two-digit years mean 20xx. Screen files and nameless files go to their date's Day Folder top level; an old person folder is split per date. Names are never changed, and a file that is not a recording — the marker file, logs, anything unrelated — stays exactly where it is and is listed in the report. Existing wrong-case or aliased parents are reported and held, and so is an occupied target even at the same size or with identical bytes; equal size or equal bytes is never proof that this tool put a file there and never authorizes removing a source. Before each move the program saves a durable operation record in its own hidden `.move-old-recordings` folder: the exact source and destination paths, the source's physical identity and content, and — when copying to another disk — its own staged copy. It prefers a move that cannot replace an existing entry; when copying is needed it verifies the complete copied bytes and publishes without replacement. A retry resumes only the exact interrupted operation its record proves, with the source, destination and content still matching; a replaced path, an unclaimed target, or a missing or damaged record preserves every file and reports the conflict. It cleans only staging files its own record ties to that operation, never overwrites or re-dates a committed move, and refuses to run while a recording is still growing. Afterwards the old folder is kept with a short report note.

**Sorting a shared legacy archive by appearance day.** A second, standalone program files participant recordings that were saved together across several days. It works from filenames and folder metadata only, never opens or copies media, and always previews before moving:

```powershell
python sort_legacy_participant_recordings.py "D:\Old Recordings" --preview
python sort_legacy_participant_recordings.py "D:\Old Recordings" --preview --show-files
python sort_legacy_participant_recordings.py --person-folder "D:\Old Recordings\Example" --output-root "D:\Old Recordings" --preview
```

- Files land in `Recordings-YYYYMMDD\<username>\<original filename>` under the archive root (or the chosen output root for one person). Screen and unnamed files stay where they are.
- Clips are grouped per exact username using the gaps between filenames' start times. Default cutoff is 360 minutes; `--gap-minutes 240` splits after 4 hours instead. Each appearance uses the first Clip's date, so a short overnight gap stays on the earlier date. Appearances spanning 24 hours or more are flagged.
- Accepted filename shapes are `<username>_YYMMDD_HHMMSS.mp4` and `<username>_YYYYMMDD_HHMMSS.mp4` (years 2000–2099). Loose Clips use the exact username prefix in the filename. Inside a person folder, a named Clip must carry that folder's exact spelling; a mismatch stays where it is and is reported in both archive and one-person modes.
- Preview is read-only and prints counts, dates, exclusions and blockers. Without a folder argument it asks for one; empty input cancels. `--show-files` adds every planned move and exclusion reason. When only some appearances are safe, the preview says plainly that it is partial and not an all-clear, lists exactly the moves eligible for approval, and separately lists each held appearance with its reason. With no eligible appearance there is no approval prompt and nothing moves.
- To move, run the same command without `--preview`, read the preview, stop any recorder or cleanup using the folder, then type `MOVE`. Anything else cancels. `MOVE` approves only the eligible moves shown; held appearances and new or changed work need their own fresh preview and approval.
- Before moving it checks every destination under its actual parent, refuses links, junctions, cross-volume moves, wrong-spelling existing folders, occupied targets, colliding planned folders or filenames, and invalid Windows names. Exact usernames in separate appearance days stay separate; case variants that would share one Person Folder on the destination are held before approval even when their filenames differ. A conflict holds only the affected appearances; when other appearances are safe, the preview lists both eligible work and held work. It saves the approved appearance/day mapping and source identities in a hidden `.legacy_sort_approved_moves_*.json` record beside the output root before moving. It moves only approved eligible Clips serially, newest first per person. A late conflict stops only the affected appearance and continues approved independent work whose evidence still holds; completed moves are never undone or duplicated. After an interruption or partial run, the next preview keeps the original approved day for unfinished Clips, shows only what remains, and asks `MOVE` again; new work still needs its own approval. A partial run is reported as partial, never as an all-clear.
- After the approved moves finish, emptied legacy person folders are sent to the Windows recycle bin only when they are the exact folder and truly empty. A folder with other files left inside, including held or mismatched Clips, stays and is reported.

## Broadcasting (optional)
The automator can send **this whole screen** out to a stream site through OBS Studio while it keeps looking after the windows. Nobody presses *Start Streaming* or *Stop Streaming*: the automator presses both, at the right moments, and keeps an eye on the stream in between.

**Broadcasting is not recording.** Recording pulls *someone else's* stream down from the network into files on this computer. Broadcasting pushes *this screen* out to a stream site. The two directions share nothing — no setting, no switch, no state — so turning one on never turns the other on, and a problem with one never touches the other.

**The one switch.** `BROADCAST_ENABLED` is the only control. It is off by default, and off means: OBS is not opened by the automator, nothing is recorded from the stream address (see Recording above — there is no outgoing stream to record), and any stream already running is stopped and OBS closed, once, so nothing is left sending your screen out. List Recordings are never affected.

**It follows the Schedule.** Inside an allowed period the stream goes live at the first check — *before* the windows are placed, by choice, so a viewer may watch the desktop, the setup clicks, or a recovery happen. The Screen Fix runs first, with `SCREEN_FIX_ENABLED` on, so a resolution or rotation change never shows up in the middle of a live picture. With that switch off the screen keeps whatever shape it happens to have and the picture follows it live: a screen of another shape is fitted into OBS's own canvas — scaled down, given black bars, or cropped at an edge, whichever way OBS is set up, and a rotation made during the run appears live. The automator never inspects the picture, never starts the stream again because of the screen, and says nothing beyond the one startup line. The fix then belongs in OBS: set its canvas to the screen's real shape, or fit the source inside the canvas that is there. When the period ends, the stream is stopped and OBS is left open and idle for the next period; when you press Ctrl+C, the stream is stopped and OBS is closed. With no `schedule.json`, every moment is allowed, so it broadcasts around the clock.

**What must already be true inside OBS.** The automator presses two buttons OBS already has, and nothing more. Before you switch broadcasting on, OBS itself must have:
- its WebSocket server turned on;
- a password set on that server, with its port and that password known to you;
- the stream destination (server address) and the stream key already filled in.

The automator never reads or writes OBS's own settings, never switches scene or profile, and never sees the stream key. Where the stream goes stays entirely inside OBS, exactly as you typed it there.

**Both programs at the same privilege level.** Start the automator and OBS with the same rights — either both normally, or both as administrator. Windows will not let a normal program open, close, or drive a program that was started as administrator, and the reverse is also true. If they differ, OBS is up and answers nothing; the check mode below is what reports that silence.

**What the automator does with OBS.** It opens OBS itself, once, when it starts — folded to the tray, so it cannot steal a click, on whatever scene it had last. It does that even when the clock is outside an allowed period, so OBS is ready the moment a period starts. If you close OBS while it is needed, it is opened again at the next check. It is left open and idle when a period ends, and closed when the run ends.

The five settings (all optional, see `example.env`):

| Variable | Default | Description |
|---|---|---|
| `BROADCAST_ENABLED` | `false` | The only switch. Accepts `true/false`, `1/0`, `yes/no`, `on/off`, any case. Anything else warns and stays off. |
| `BROADCAST_OBS_HOST` | `127.0.0.1` | Where OBS's remote control listens. |
| `BROADCAST_OBS_PORT` | `4455` | Its port. |
| `BROADCAST_OBS_PASSWORD` | *(empty)* | The WebSocket password. Empty is accepted here; OBS itself then refuses and the log says why once. |
| `BROADCAST_OBS_PATH` | `C:\Program Files\obs-studio\bin\64bit\obs64.exe` | The OBS program. A missing file is logged once and broadcasting is off for that run; the window job keeps running. |

An empty host or an empty program path falls back to the default in the table, with one warning, rather than leaving broadcasting half-configured.

**Check a new machine (`--check-obs`).** Before anything goes live on a computer, ask the automator whether that computer is ready:

```bash
python main.py --check-obs
```

It reports six things, one line each, and then stops. It never opens OBS, never starts or stops a stream, and never touches a window, the screen, or the rotation, so it is safe on a machine that is mid-shift.

1. whether the switch is on;
2. whether the OBS program file is really there at `BROADCAST_OBS_PATH`;
3. whether a password is set — said as *set* or *not set*; the password itself is never printed;
4. whether OBS is running right now;
5. what OBS answers about the stream: `live`, `idle`, or the reason it could not be reached;
6. whether broadcasting would be live at this moment, given the clock and the Schedule.

It ends with exit code `0` when OBS answered, and `1` when it did not — so a script can tell the two apart, and so can you with `$LASTEXITCODE` in PowerShell. The lines also land in `telegram_monitor.log`, like every other log line. Given `--dry-run` at the same time, the check wins and nothing else runs.

The first run on a new computer, in this order:

1. With `BROADCAST_ENABLED=false`, start the automator once. The log says broadcasting is off and the window job works as always.
2. Turn the switch on and run the check mode. It must say `idle` (or `live`, if a stream is running), or name exactly what is missing.
3. Only then run for real, inside an allowed period.

No step in that list can start a stream by itself.
**The quiet facts.** Nothing here needs your attention while it is working:
- OBS closed by you is opened again at the next check, and the stream follows. That is limited to three reopenings per allowed period (the Restart Budget), counted afresh at the start of each period.
- OBS that stops answering — refusing, timing out, or rejecting the password — is killed and opened again after about two minutes of silence, also counted against those three. When the three are used up, the log says so once and OBS is left alone until the next period.
- A stream that drops is started again at the next check: one warning, then one line when it is back.
- A start the stream site refuses (a wrong key, a rejected account, an encoder problem) is retried at every check, forever, without spending a reopening: one warning when the trouble appears and one line when it clears. The automator cannot say which of those it is — OBS's own log holds the reason.
- A rehearsal (`--dry-run`) never opens OBS and never goes live. With the switch on, a stream it finds running is stopped.
- With the switch on, a stream left running by a crash is stopped at the first check outside an allowed period, on the next startup. With the switch off, the automator stops such a stream and closes OBS too — once — so nothing keeps sending your screen out.
- Recording and broadcasting never run together. With `BROADCAST_ENABLED` off there is no outgoing stream at `RECORD_STREAM_URL`, so nothing is recorded from it whatever `RECORD_MODE` says; an empty address or a missing recorder program is not reported as a fault then. The List Recorder keeps recording the people on its list either way.
- While OBS is silent, each check waits up to three seconds for the answer before doing its window work, so the cycle is slower until OBS answers again.
- Broadcast trouble never stops the window job. Telegram keeps being managed exactly as usual, and the automator never exits because of OBS.

## List Recording (optional)
A second, separate program records **everyone on the live stream list** — the people a local bridge reports as streaming right now. The automator starts and watches it for you when `RECORD_LIST_ENABLED` is on: it starts it, starts it again if it dies, and stops it when you stop the automator. You can still start it by hand in its own console. It reads no Recording Mode, and reads `schedule.json` only to answer which day a Clip belongs to — never to decide when recording runs. It does no window or screen work.

It needs two things: the list address answering, and the recorder program available. The list is a plain JSON array published by the bridge (`STREAMS_URL`, `http://127.0.0.1:8479/` by default). The recorder program is `STREAMS_FFMPEG_PATH` (`ffmpeg` by default). If the recorder program cannot be found the program says so and stops, because nothing could ever be recorded; every other problem is only logged and the program carries on.

```bash
python record_streams.py
```

The program reads the list every few seconds and keeps one recording per person on it. Press **Ctrl+C** to stop it when you started it by hand; either way, every open file is closed properly first, so the last file plays to its end, and no recorder is left running behind it. A copy the automator had to kill still leaves files that play, but they may end mid-stretch.

The nine settings (all optional, see `example.env`):

| Variable | Default | Description |
|---|---|---|
| `STREAMS_URL` | `http://127.0.0.1:8479/` | The Stream List address. |
| `STREAMS_POLL_SECONDS` | `5` | Seconds between two readings of the list. |
| `STREAMS_CLIP_SECONDS` | `900` | Length of one file, in seconds. 15 minutes. |
| `STREAMS_RECONNECT_SECONDS` | `5` | Wait after a stream drops before each reconnection attempt. |
| `STREAMS_RETRY_LIMIT` | `2` | Reconnection attempts per drop before the person is given up. |
| `STREAMS_RETRY_RESET_SECONDS` | `120` | How long a reconnected stream must last to count as a good run and give the person their attempts back. |
| `STREAMS_FFMPEG_PATH` | `ffmpeg` | The recorder program. A bare name is looked up on the system path; a full path is used as given. |
| `STREAMS_DISK_WARN_GB` | `10` | Free space, in gigabytes, below which a warning is logged once per crossing. |
| `STREAMS_DISK_STOP_GB` | `2` | Free space, in gigabytes, below which every List Recording stops. Must be below the warning level. |

It also reads `RECORDINGS_DIR`, `FOLDER_PREFIX` and `LOG_LEVEL`, exactly as the automator does. Those three are the only shared values.

**Where Clips land.** Inside `RECORDINGS_DIR`, in a Day Folder named for the Clip's Recording Day, every person gets a folder of their own named exactly after them, and all their Clips for that day go in it. A List Recording is named after the person first, then its day and start: `Clips-20261025\Alif_Naim\Alif_Naim_20261025_143000.mp4` is the person `Alif Naim`, starting on 2026-10-25 at 14:30:00, in their own folder inside that day's Day Folder. The shape is the Clean Name, an underscore, a four-digit year, month, day, underscore, hour, minute, second, then `.mp4`, and the date is the Clip's Recording Day — so a Clip starting just after midnight inside a range that began yesterday carries yesterday's date and sits in yesterday's folder. In the Clean Name, spaces become underscores and the characters Windows refuses in a file name become underscores. Two usernames that clean to the same exact base get `_2`, `_3`, and so on appended to that full base with their own letters kept; a difference in capital or lowercase letters alone never adds a suffix, and a name that itself ends in `_2` is a different full name, never a suffix to strip or re-clean. Their folders get the same name as their Clips. The folder is made when the person's first recording of the day starts; if it cannot be made, the start fails honestly, is logged and retried, and never falls back to writing at the top level. A Person Folder is made once and used for the whole day: the Daily Cleanup later moves that person's day file to the top of the Day Folder and sends the emptied folder to the recycle bin (see "Daily Cleanup" above). Clips recorded before Day Folders existed stay flat where they are until the one-off move puts them right. The leading name is what tells the two kinds of file apart: a List Recording starts with the person's name, the automator's own files start with the year, e.g. `20261019_140000.mp4`, and those sit at the top of the Day Folder, not in a person's folder.

**Exact usernames and folder claims.** The Stream List gives each person's exact trimmed username. `Ada` and `ada` are two different people even at the same stream address: each has their own absence grace, retry count, recording state and later return, and a change only in letter case is a departure and arrival — it never transfers the old person's folder, Clean Name or stream. An exact repeat of the same trimmed username keeps the first entry only. Before writing a Clip, the recorder makes a durable claim linking the exact username, its Clean Name and its Person Folder for that day in the hidden `.list_recorder_claims` folder beside the Day Folders. The claim sits outside the recyclable Person Folder, so cleanup never counts it as footage and can still recycle the empty folder. An existing valid claim wins; otherwise the first successful claim in Stream List order gets the slot. A departing person, the recorder starting again, and recycling a finished folder do not transfer that day's claim to someone else, and a new day allocates independently. The first Clip filename also gets a durable reservation, so the recorder starting again in the same second cannot overwrite footage.

**Recording identity CSV.** When a List Recording child actually produces its first nonempty Clip, the Day Folder gets one fixed UTF-8 file at its top called `recording-identity.csv`, with the header `recording_date,started_at,telegram_user_id,username,first_clip`. Each row records the latched Recording Day, the local start time just before that child launched with a UTC offset, the publisher's validated Telegram account ID (blank when unknown), the exact trimmed username, and the first Clip's path relative to the Day Folder using `/`. A reconnect or later return that produces a Clip adds another row, while routine file splits add none; a failed launch or no output adds no row. Usernames are never changed in the CSV, and no ID is added to any media filename. Open or import the CSV in spreadsheet software with its columns set as text: that keeps long ID digits and arbitrary usernames from being converted into numbers or formulas. The Daily Cleanup ignores this file; it is observation evidence, not media or a roster. Stream List replies may carry `telegram_user_id` as a JSON string of canonical decimal digits (`1` through `1099511627775`), or omit it or give `null` when unknown. A malformed ID makes that one item ineligible without guessing an ID from the stream URL; two usable rows asserting different known IDs for one exact name, or a different known ID on the same Recording Day after one was already reserved, hold that exact name without changing anyone else's recording.

**An older folder is not adopted just because its spelling matches.** A pre-existing Person Folder is reused only when a durable claim or other trusted ownership evidence ties it to the same exact username. An unclaimed folder left by an older version, a differently spelled folder, a replaced folder, or an incomplete claim holds that one person and is reported in the log; everyone else keeps recording. The recorder neither renames that folder nor invents a suffix to get around it. On upgrading with an already populated Day Folder, this can hold one person for that day until the folder is independently proved or a later day offers a free path; there is no automatic migration, and Daily Cleanup can still verify the existing exact-name Clips in that folder.

**Files roll every 15 minutes.** One file covers one stretch of one person's stream. When it reaches `STREAMS_CLIP_SECONDS` (15 minutes by default) the recorder closes it and starts the next one, each file playable on its own. The source only makes a clean cut point about every 30 seconds, so a file may run a few seconds over or under the length you set.

**When someone leaves.** A person is recorded while they are on the list. Missing from a single reply changes nothing; missing from two replies in a row (about ten seconds at the default poll) means they left, and their file is closed properly. A reply that cannot be read at all proves nothing either: a bridge restart or a dropped connection stops no recording, the failure is written to the log, and the log says so when the list answers again.

**A stream that dies but the person stays listed.** The recorder waits `STREAMS_RECONNECT_SECONDS` and tries again, up to `STREAMS_RETRY_LIMIT` times. A stream that cannot be started at all counts the same way. When the attempts are used up the person is **Given Up**: no more attempts while they stay listed, with one line in the log saying why. They are recorded again once they leave the list and come back, or if their stream address changes. A reconnected stream that lasts longer than `STREAMS_RETRY_RESET_SECONDS` counts as a good run, so a later drop gets the two attempts back.

**The disk guard works like the automator's.** Free space under `STREAMS_DISK_WARN_GB` logs one warning and recording continues. Free space under `STREAMS_DISK_STOP_GB` stops every List Recording so the disk never fills, and nothing new starts until space is back at the warning level. No Clip is ever deleted. Stopping for the disk is not the person's fault, so everyone starts over when space returns, including a person who had been given up.

**Where it writes.** Its own log file, `record_streams.log`, next to the program — and its console, when you start it by hand. Non-Latin names survive in it. The automator's `telegram_monitor.log` is never written to.

**What it does not do.** No Recording Mode. It records on the Stream List's schedule, not the automator's: it records at 3 a.m. as happily as at noon. No Telegram and no screen work: it never moves a window, clicks, or changes the resolution. It is not a Clip manager: it never deletes, moves, compresses, or uploads a file. It does not install itself as a service or a scheduled task. With the switch on, the automator starts and stops it with its own run; with the switch off, you do.

**Both programs at once.** It runs alongside the automator, and with `RECORD_LIST_ENABLED` on it always does. Both share the Day Folder layout and neither disturbs the other: the automator's own files sit at the top of a Day Folder, each person's Clips sit one level down in that person's folder, and the two sets of names cannot clash because one kind leads with the person's name and the other with the year. The disk simply fills faster when both are recording.

## Configuration (`.env`)
All settings are optional and fall back to sensible defaults (see `example.env`):

| Variable | Default | Description |
|---|---|---|
| `TELEGRAM_PATH` | the usual per-user Telegram install | The Telegram program file, not its folder. A missing line, or an empty value, uses `%APPDATA%\Telegram Desktop\Telegram.exe`. When the named file is missing, the automator keeps running but does no Telegram or window work until it is back. |
| `PRIMARY_WINDOW_TITLE` | `Telegram` | The exact title of the first Telegram window (the Primary Window). Set it when a community fork names its window differently. A window whose title only mentions this text is never taken. |
| `SECOND_WINDOW_TITLE` | `secondWindowTitle` | Exact title of the secondary window to control. |
| `SCREEN_RESOLUTION` | `1920x1080` | Expected screen resolution, enforced every cycle. |
| `SCREEN_ROTATION` | `0` | Expected screen rotation in degrees: `0`, `90`, `180`, or `270`. |
| `SCREEN_FIX_ENABLED` | `true` | Are the screen's Rotation and size enforced? On: the screen is checked every cycle and corrected to `SCREEN_RESOLUTION` and `SCREEN_ROTATION`, then put back the way it was found when the run ends. Off: the screen is never checked, set or put back, and one line at startup says whether this screen already matches the settings. Accepts `true/false`, `1/0`, `yes/no`, `on/off`, any case. |
| `CLICK_POINTS` | `44,240;207,119;755,113` | Semicolon-separated `x,y` click targets inside the Telegram window, in 100% scaling pixels. |
| `SECOND_WINDOW_SIZE` | `1280x1032` | Secondary window size as `WxH`, or `maximized` to maximize it. |
| `SECOND_WINDOW_POS` | `0,0` | Secondary window position as `x,y`. |
| `KILL_COOLDOWN_SECONDS` | `60` | Seconds to wait after killing Telegram before retrying. |
| `SECOND_WINDOW_RETRY_LIMIT` | `3` | Click retry attempts before recovery kicks in. |
| `CLICK_RETRY_INTERVAL` | `3.0` | Seconds between click retry attempts. |
| `CLICK_DELAY_SECONDS` | `0.5` | Seconds to wait after each click of the click sequence before the next one. Fractions allowed; raise it when a slow machine misses the next click. The other pauses around the window work keep their own fixed timing. |
| `WINDOW_RAISE_MODE` | `quiet` | How the window is raised before the clicks. `quiet` leaves whatever you are doing in front and clicks the window anyway; `force` pulls Telegram over your work first. Anything else warns once and falls back to `quiet`. See "The click and the window" above. |

The twelve recording settings are listed in "Recording" above, the nine List Recording settings in "List Recording" above, and the five broadcasting settings in "Broadcasting" above.

**If the Telegram program is missing.** When the file `TELEGRAM_PATH` names is not there — or when the default location is empty too — the automator keeps running and says so once, but it does no window work at all: no launching Telegram, no Click Sequence or Click Retry, no resizing, restoring, or activating its window, no Target Window work, and no Recovery. The Screen Fix and broadcasting carry on, the automator's own recording and the List Recorder are untouched, and the check repeats every few seconds, so putting the file back resumes everything by itself. The log speaks once when the file goes missing and once when it comes back.

## The click and the window

A physical mouse click lands on whatever window is on top at that pixel. It does not need the window to have focus. That single fact decides how the automator treats the Telegram window before it clicks.

**It does not take the front by default.** `WINDOW_RAISE_MODE=quiet` (the default) makes the Click Sequence put the window on screen and leave it there: the window is restored if minimized, shown if hidden, and clicked. Whatever you are working in keeps the front the whole time. The only things that stop a click are real ones: the window cannot be found, it is not on screen and cannot be shown, or a Click Target stays covered by another window.

**A refusal is information, never a failure.** Windows refuses to hand the front to a program nobody is looking at — that is the foreground lock, and a background automator meets it constantly. Under `force`, when the front request is refused anyway, the automator writes `Windows would not switch focus; carrying on.` and keeps clicking. That line is normal and harmless. Under the default `quiet` the front is never asked for, so the line cannot appear at all.

**`WINDOW_RAISE_MODE=force` is the other choice.** It pulls Telegram in front of whatever you are doing first, so the window pops over your work and — when Windows allows the switch — ends up focused. It does that once per click run, not once per step: the resize and the tray return only make the window visible. Pick it only if a specific control turns out to need the keyboard while it is clicked; leave the default until then. (Whether any Telegram control really needs focus is still open.)

**A Click Target that is not on top of Telegram is uncovered, not skipped.** Right before each click the automator asks two things: does that pixel lie inside the Telegram window at all, and which window sits on it. A pixel outside the window would land beside Telegram just as surely as one another window covers, and both are the same plain failure. For a pixel inside the window, if another window is over it, Telegram is briefly put above every ordinary window (which needs no focus at all), the pixel is asked about again, and the click goes ahead. A target that stays covered — and any check that cannot be answered at all — is one of the real failures, reported in plain words. Whatever the sequence lifted is put back on the way out, and only a lift this run made is put back: a Telegram you keep always-on-top yourself is your choice and is never taken away. So the Target Window the third click opens is never left trapped behind Telegram.

### Before a background run

These are environment cases, not bugs. In any of them the clicks are silently dropped no matter what the tool does about focus, and Windows reports nothing:

- Telegram runs **as administrator** while the automator does not (or the reverse). Windows blocks input from the lower-privilege program to the higher one without an error. Start both the same way.
- The screen is **locked**.
- The remote-desktop session is **minimized or disconnected**.

Whether a run can really click is only provable on the real machine; a manual checklist kept with this change's ticket folder walks through it step by step.

## About pixel targeting
Every size and coordinate in `.env` (`CLICK_POINTS`, `SECOND_WINDOW_SIZE`, `SECOND_WINDOW_POS`, and the built-in Telegram window size) is measured in **100% scaling pixels**.

The script reads the monitor's display scaling (100%, 150%, 200%, ...) at runtime and converts these values to real screen pixels automatically, so the same `.env` values work at any scaling. No manual adjustment is needed.

To measure Click Targets, use a tool like AutoIt3 (Au3Info.exe) while your display scaling is at **100%**. If you must measure at a different scaling, divide the measured pixel by your scaling factor (e.g. 66 px measured at 150% → write 44).

The script logs the scale factor and the real pixel positions it clicks, so you can verify targeting in `telegram_monitor.log`.

## How it Works
1. **Schedule Gate** (optional): If `schedule.json` exists and the current time is outside all allowed ranges, stops Telegram (if running), skips all other work this cycle (no screen enforcement), and waits for the next range. Everything below is skipped while suspended.
2. **Detection**: Checks the Windows process list for the program named by `TELEGRAM_PATH` — the usual `Telegram.exe` install unless you changed it. While that file is missing, all window work is refused and everything else carries on.
3. **Screen Fix**: Every cycle, compares actual rotation and resolution against `SCREEN_ROTATION` / `SCREEN_RESOLUTION`. When either is off, it fixes both in one pass — turn the screen to Rotation 0 (horizontal), set the resolution there, then turn the screen to the configured rotation. Each move is verified by reading the screen back and retried up to two times. If the first turn fails, the resolution step is skipped that cycle (the resolution is never set on a sideways screen); if the resolution step fails, the screen still finishes at the configured rotation; whatever is still off is retried next cycle. All of this is skipped entirely while `SCREEN_FIX_ENABLED` is off (see "Screen Fix" above).
4. **Setup**: Launches Telegram, resizes it to its fixed 800x600 working size, and clicks the configured `CLICK_POINTS` inside. A window that comes up minimized to the tray is brought back on screen first.
5. **Adjustment**: Moves and resizes the secondary window specified in your `.env` (or maximizes it).
6. **Monitoring**: Stays active:
   - If the Telegram process disappears, re-runs the full setup.
   - If Telegram is running but its window is minimized to the tray, brings it back on screen and sets it to 800x600 again.
   - If the secondary window is lost while Telegram is running, retries the click sequence up to `SECOND_WINDOW_RETRY_LIMIT` times (spaced by `CLICK_RETRY_INTERVAL`); if that fails, kills Telegram and waits `KILL_COOLDOWN_SECONDS` before relaunching Telegram.

## Tested on
Microsoft Windows with a 1080p (100% scaling) monitor as primary monitor.

## Troubleshooting
- **Coordinates**: Click coordinates are measured at 100% scaling; the script compensates for other scaling factors automatically. See "About pixel targeting" above.
- **Window Titles**: The first Telegram window is found by the exact title in `PRIMARY_WINDOW_TITLE` (default `Telegram`). The secondary window title in `SECOND_WINDOW_TITLE` must be exactly as it appears in the taskbar.
- **Resolution/Rotation keep changing**: Check `SCREEN_RESOLUTION` and `SCREEN_ROTATION` in `.env`; the Screen Fix enforces these values every cycle and logs mismatches to `telegram_monitor.log`. If the changing is your own doing and you want it kept, turn `SCREEN_FIX_ENABLED` off: the automator then leaves the screen alone — no per-cycle correction and no putting anything back — and says once, at startup, whether the screen matches the settings.
- **`Size tool refused: Couldn't find a matching Display Mode.`**: the resolution tool does not match a size alone. It matches five fields at once — width, height, refresh rate, bit depth and orientation — and whatever it is not told is assumed: 60 Hz, 32-bit, orientation 0. The Screen Fix reads the tool's own mode list first and asks only for a row that list offers, so this line means the wanted size is not offered on the display that was asked. It never talks to any display but the Windows **main** display, which is the usual cause: the size may belong to another screen. Make the screen meant here the main display in Windows settings. The line is a warning, not a failure: the screen still finishes at the configured rotation, the cycle retries, and a log with many of them means the size can never be set rather than that something crashed. Escape sequences are stripped, and only the tool's words decide — its exit code is always `0`.
- **`Windows would not switch focus; carrying on.`**: normal and harmless. It appears under `WINDOW_RAISE_MODE=force`, when the force attempt itself was refused: the window did not come forward, so the click sequence carries on anyway. Nothing is broken and nothing needs doing. Under the default `quiet` the front is never asked for, so the line cannot appear at all.
- **The old "fake error" (`0 - The operation completed successfully` in your older logs)**: it is gone, and it never meant a failed click. It was the window helper reporting "the front was refused": Windows leaves no error number when it declines to switch focus, so the library printed the empty slot, which Windows words as "the operation completed successfully". The run used to give up on that; now the refusal is one plain note and the clicks carry on. Nothing to fix.
- **Clicks land on the wrong thing**: the click target is not on top of Telegram. Either something sits over it, so the click reaches that instead, or the coordinate lies outside the Telegram window altogether. The automator uncovers what it can by briefly putting Telegram above the other windows, and says so when a target cannot be cleared (`A click target is covered by another window and could not be uncovered.`). Close or move whatever is over the window, recheck the Click Target against the 800x600 working size, and check the run preconditions above: an elevated Telegram, a locked screen, or a disconnected remote-desktop session drops clicks silently, with nothing in the log at all.
- **The window cannot be seen, or the click sequence stops with an unexpected problem**: `The Telegram window is not on screen and could not be shown.` means the window was hidden or minimized and showing it did not work; `The click sequence hit an unexpected problem.` is the catch-all, and the exact cause sits in the debug line above it. Both are real failures, and the usual retry or recovery handles them.
