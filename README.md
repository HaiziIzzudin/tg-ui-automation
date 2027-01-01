# Telegram Automator - Windows operator guide

This guide is written as a sequence of steps. Follow the sections in order on a new computer. Later, jump straight to the section for the task you need. Every step says what to do and what you should see; the full settings tables are at the end.

Android Termux is a separate setup that runs only manual Daily Cleanup; see [termux/README.md](termux/README.md).

## 1. Start here

### Step 1 - Know the five pieces

| Piece | What it does | How you start it |
|---|---|---|
| **Automator** (`main.py`) | Keeps Telegram at its fixed size, performs the click sequence to open your target window, recovers Telegram when it disappears, keeps the screen at the configured size and rotation, follows `schedule.json`, can record the outgoing stream, can drive OBS, supervises the List Recorder and the Daily Cleanup, and can request an opt-in Windows restart after a safe handoff. | `python main.py`, or the foreground launcher `launch-automator.cmd` |
| **OBS Studio** (separate program) | Sends this whole screen to a stream site. The Automator only presses Start Streaming and Stop Streaming over OBS's WebSocket server; OBS owns the scene, destination and stream key. | Started by the Automator when broadcasting is on; you configure OBS once by hand |
| **Screen recording** (inside the Automator) | Records the broadcast's outgoing stream address into timestamp-named Clips in Day Folders, only while the Automator runs. It is the Automator's own recording mode, separate from List Recording. | Switch `RECORD_MODE` plus `RECORD_STREAM_URL`; requires the Broadcast Switch on |
| **List Recorder** (`record_streams.py`) | Records every person on the live Stream List into that person's own folder inside the day's Day Folder, with an optional allow/deny policy and an identity CSV journal. It does no window or screen work and reads the Schedule only to name the Recording Day. | Started and watched by the Automator when `RECORD_LIST_ENABLED` is on, or run by hand |
| **Daily Cleanup** (`daily_cleanup.py`) | Turns one person's Clips for one Recording Day into one checked day file at the top of the Day Folder, recycles proved-eligible Originals and emptied folders, and keeps a day note. | Handed one finished day by the Automator, or run by hand on one Day Folder |

### Step 2 - Check Windows requirements

Before you start, confirm each item:

- [ ] Windows 11 or Windows 10, 64-bit.
- [ ] Python 3.12 in a virtual environment (the default is `.venv` beside the program; the launcher can use one custom virtual-environment folder).
- [ ] Dependencies installed with `pip install -r requirements.txt` (`pyautogui`, `pygetwindow`, `psutil`, `python-dotenv`, `send2trash`, `pytest`, `rotate-screen`, `obsws-python`, and Windows-only `colorama>=0.4.6`).
- [ ] `ffmpeg` reachable on `PATH` or named by a setting. `ffprobe` is needed by the Android cleanup, not the Windows flow.
- [ ] `SetResolution.exe` and the `tools\untrunc\untrunc.exe` folder still sit beside the programs.
- [ ] You can edit `.env` and `schedule.json` as plain text and run commands in PowerShell or a command prompt. Coding experience is not needed.

### Step 3 - Pick the right next section

- First time on this computer: continue to section 2.
- Desktop windows, clicks or screen size: section 3.
- OBS broadcast, screen recording or List Recording: section 4.
- Daily Cleanup, repair or recycle results: section 5.
- Old recordings from before Day Folders: section 6.
- Task Scheduler or planned Windows restart: section 7.
- Exact setting names, defaults, files and exit codes: section 8.

**Android boundary.** The phone setup runs only manual Daily Cleanup through its own allowlisted bundle and private JSON settings. It does not use `requirements.txt`, `.env`, Windows tools, Colorama, recording, OBS, the Schedule, or reboot state. Follow the separate guide at [termux/README.md](termux/README.md).

## 2. First Windows run

Follow these steps once on a new Windows computer.

### Step 1 - Put the checkout in place

1. Put the repository in a folder whose path you know. Paths may contain spaces.
2. Open PowerShell or a command prompt in that folder.

### Step 2 - Create the Python environment

1. Run:

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

2. Check that the last command ends without an error.

If you prefer another virtual environment, keep it outside or beside the checkout. Pass its absolute folder to the launcher later (section 7). The launcher uses `<checkout>\.venv\Scripts\python.exe` by default, or `<custom folder>\Scripts\python.exe` when one absolute folder is supplied. It never falls back to bare `python` or `pythonw`.

### Step 3 - Confirm the required tools

1. Run `ffmpeg -version`. If it is not found, set `RECORD_FFMPEG_PATH` or `STREAMS_FFMPEG_PATH` to the full program path, or add `ffmpeg` to `PATH`.
2. Confirm `SetResolution.exe` and the `tools\untrunc\` folder are still in the checkout.

### Step 4 - Create or update the settings file

1. Copy `example.env` to `.env` in the checkout root.
2. Edit the lines you need. Never commit `.env`; it can hold the OBS password and the GitHub policy token.
3. Apply these rules:
   - Every setting is optional and has a default. Missing lines use defaults.
   - Values already present in the Windows process environment win over `.env` (this is how the launcher forwards an inherited override to owned helpers).
   - Secrets belong only in the protected local `.env`, not in task arguments, launcher files or logs. The example template uses placeholders only.
   - Settings are normally read once at startup. Schedule edits are the exception: `schedule.json` is re-read on each monitor cycle, and a policy file is re-read live by the List Recorder.
   - To migrate an existing `.env`, compare it with the new `example.env` and add only the settings you want. Never replace a working file wholesale, and do not rename or remove keys: this release keeps every existing key. Section 8 lists every key and its default.

### Step 5 - Decide whether to use OBS

Broadcasting is off by default. If you do not need broadcasting now, skip this step.

1. Configure OBS itself first (section 4): enable its WebSocket server with a password, enter the stream destination and stream key in OBS.
2. Put the same WebSocket host, port and password in `.env`.
3. Remember: the Automator never reads or writes OBS's scene, profile, server address or stream key.

### Step 6 - Learn the manual commands

Run these from the checkout so relative paths and the checkout's `.env` behave predictably:

```powershell
.\.venv\Scripts\python.exe main.py
.\.venv\Scripts\python.exe main.py --dry-run
.\.venv\Scripts\python.exe main.py --check-obs
.\.venv\Scripts\python.exe record_streams.py
.\.venv\Scripts\python.exe daily_cleanup.py --check-cleanup "D:\Recordings\Clips-20260105"
.\.venv\Scripts\python.exe daily_cleanup.py "D:\Recordings\Clips-20260105"
```

`python` also works when that virtual environment is active. `main.py` refuses to start outside Windows with a plain message and exit code 1.

### Step 7 - Learn the visible launcher

`launch-automator.cmd` runs the Automator in the foreground in a visible console. It works from any current folder, resolves the checkout from its own location, sets the checkout as the working directory, and returns the Automator's exit code unchanged.

```cmd
"C:\path with spaces\launch-automator.cmd"
"C:\path with spaces\launch-automator.cmd" "D:\custom env with spaces"
```

Check each point:

- No argument uses the checkout's `.venv`.
- One argument must be an absolute virtual-environment folder; it uses that folder's `Scripts\python.exe`. The virtual environment selects Python only; the settings file is still the checkout's `.env`.
- Bad arguments, a missing interpreter, or an interpreter that cannot start produce a plain message and exit code 2. There is no fallback interpreter, no detach, no `pythonw`, and no "press any key" pause.
- Each launch replaces one short per-user diagnostic file, `%LOCALAPPDATA%\tg-ui-automation\launcher-startup.log` (or `%TEMP%\tg-ui-automation\...` if local app data is unset). It records the checkout, interpreter and exit status only; never secrets.
- Launcher preflight messages stay plain. The Automator's own output keeps its normal console colors.

Only one long-running Automator may run on a machine. Both a manual normal launch and a Task Scheduler normal launch share the same single-instance guard, checked before normal work; a second copy is refused with a logged error and exit code 1. A dry run is not blocked by that guard because it does no normal work.

### Step 8 - Run a rehearsal

1. Run `.\.venv\Scripts\python.exe main.py --dry-run`.
2. Watch what happens:
   - It runs the Screen Fix for real unless `SCREEN_FIX_ENABLED` is off.
   - If Telegram is already running, it closes it, launches it fresh, resizes it, and performs the first two Click Sequence clicks for real. The third click and all target-window work, click retry and Recovery are skipped.
   - It leaves Telegram open for inspection when done, and restores the screen on the way out when the Screen Fix is on.
   - It never records, never opens OBS, never starts the List Recorder, never hands a day to cleanup and never requests a reboot. With `BROADCAST_ENABLED` on, an already-running stream is stopped as in a normal run.
   - Outside the allowed hours it rehearses nothing and stops; any running Telegram is still closed.

### Step 9 - Run the OBS readiness check

Skip this step if you do not use broadcasting. Otherwise run `.\.venv\Scripts\python.exe main.py --check-obs`.

Check what it prints: one line each for the Broadcast Switch; the OBS program file; whether the OBS password is set (never the value); whether OBS is running; what OBS answers about the stream (`live`, `idle`, or why it could not be asked); and whether broadcasting would be live now for the clock and Schedule.

The check exits with code `0` when OBS answered and `1` when it did not. It does not touch the windows, screen, rotation, recording or List Recorder. It starts after the Schedule file is validated, so a broken startup `schedule.json` still refuses the command. If given with `--dry-run`, the OBS check wins and nothing else runs.

### Step 10 - Start the Automator normally

1. Run `.\.venv\Scripts\python.exe main.py`, or use `launch-automator.cmd` (section 7 for Task Scheduler).
2. Leave the visible console open while it runs.

### Step 11 - Start the List Recorder by hand (optional)

Run `.\.venv\Scripts\python.exe record_streams.py`. This works whether the Automator's List Recorder switch is on or off; section 4 explains the settings and layout.

### Step 12 - Stop cleanly and find the logs

1. Press **Ctrl+C** in the Automator console to stop normally.
2. Check the stop order: the Automator stops the List Recorder first (giving it up to ten seconds to close its Clips), then its own screen recording, then a running cleanup child, then the broadcast and OBS, and finally restores the screen if `SCREEN_FIX_ENABLED` is on.
3. Recording and cleanup faults are logged rather than raised; only a filled disk stops a run.
4. Find logs beside the programs. They rotate at about 5 MB with five kept copies:
   - `telegram_monitor.log` - the Automator (console output is mirrored; saved logs are plain, without terminal color codes).
   - `record_streams.log` - the List Recorder (also prints when run by hand).
   - `cleanup.log` - Daily Cleanup (also mirrored to the console).
   - The legacy tools keep their own log or report files (section 6).

`telegram_monitor.log` is never written by the other programs.

## 3. Desktop and Schedule

Follow these steps to make the desktop work and then control when it runs.

### Step 1 - Set the exact window titles

1. Set `PRIMARY_WINDOW_TITLE` to Telegram's exact window title (default `Telegram`). A title that merely contains that text is not taken. Community forks set their own exact title.
2. Set `SECOND_WINDOW_TITLE` to your target window's exact taskbar title. The template shows a placeholder; replace it.

### Step 2 - Set the Target Window size and position

1. Set `SECOND_WINDOW_POS` to `x,y` (default `0,0`).
2. Set `SECOND_WINDOW_SIZE` to `WxH` or `maximized` (default `1280x1032`).
3. Know the limit: the Target Window is clamped to the live screen size and is never enlarged past it.

### Step 3 - Set the Working Size and Click Points

1. Know that the Primary Window is always returned to its **Working Size** of 800x600 (100%-scale pixels) after launch and after Tray Restore.
2. Set `CLICK_POINTS` to a semicolon-separated list of `x,y` Click Targets measured from the Primary Window's top-left corner in 100%-scale pixels.
3. Convert for display scaling: all sizes, positions and points are converted at runtime by the **Scale Factor** (100%, 150%, 200%, ...). Measure points at 100% scaling, or divide a measured pixel by the scaling factor (66 px at 150% becomes 44).
4. Tune timing if needed:
   - `CLICK_DELAY_SECONDS` is the pause after each click of the Click Sequence (default `0.5`).
   - `CLICK_RETRY_INTERVAL` spaces retries.
   - `SECOND_WINDOW_RETRY_LIMIT` is the number of retries before Recovery.
   - `KILL_COOLDOWN_SECONDS` is the wait after Recovery kills Telegram.

### Step 4 - Choose how the window is raised

1. Pick `WINDOW_RAISE_MODE=quiet` (default) or `force`.
2. Know the difference:
   - `quiet` puts the Primary Window on screen if hidden or minimized, never asks for the front, and clicks; whatever you are doing keeps the front.
   - `force` pulls Telegram over your work once per click run.
3. Know the warning behavior: Windows refusing the front is a warning note (`Windows would not switch focus; carrying on.`), not a failure.
4. Know covered clicks: each Click Target is checked just before clicking; it must lie inside the Primary Window, and if another window covers it, Telegram is briefly lifted above ordinary windows and checked again. A target that stays covered is a real failure named in the log; a lift the Automator made is undone on the way out, while an always-on-top choice you made yourself is left alone.

### Step 5 - Know the recovery behavior

1. Tray Restore brings a hidden-in-tray Primary Window back on screen and puts it back at 800x600.
2. If Telegram disappears, the full setup sequence runs again.
3. If only the Target Window is lost, the Click Sequence is retried up to the limit; when exhausted, Recovery kills Telegram, waits the cooldown, and relaunches it.

**Before a background run**, these are environment limits, not bugs: Telegram running as administrator while the Automator does not (or the reverse), a locked screen, or a minimized/disconnected Remote Desktop session silently drop mouse clicks. Start both programs at the same privilege level and keep the desktop unlocked and visibly connected.

### Step 6 - Configure Screen Fix

1. Decide whether to keep `SCREEN_FIX_ENABLED` on (default `true`) or off.
2. Set `SCREEN_RESOLUTION` (`WxH`) and `SCREEN_ROTATION` (`0`/`90`/`180`/`270`).
3. With Screen Fix **on**, each cycle keeps the primary screen at those values. When something differs, it makes three checked moves in fixed order:
   1. turn to Rotation 0 (horizontal) and verify;
   2. set the configured size there, but only when the size is still not right once horizontal, choosing a real mode from the resolution tool's own mode list (prefers 32-bit, then highest refresh; never invents a mode or changes refresh);
   3. turn to the configured Rotation and verify.
4. Know the limits: each move gets at most two attempts; a failed first turn ends that cycle's fix; a failed size move never blocks the final turn; the resolution tool is judged by its words, never by its exit code (it exits 0 either way), and the settled size is read back.
5. With Screen Fix **off**, the screen is never checked each cycle, its launch arrangement is never read, and nothing is restored. One startup line says the switch is off, and a second line says whether the screen already matches the settings. The Target Window clamp still uses whatever size Windows reports live.
6. Know that Screen Fix **on** also reads the screen's Launch Arrangement (rotation and size) once at launch and restores it in reverse order when the run ends (Ctrl+C or rehearsal finishing). Telegram, recording, the List Recorder, cleanup and the Schedule behave the same either way.

### Step 7 - Create the weekly Schedule

1. Put `schedule.json` beside the programs. If it is **absent**, every moment is allowed (24/7).
2. Know that the Automator is the time keeper: it never exits on schedule. Outside an allowed period it stops Telegram (Shutdown) and enters Suspend (no window or screen work) while the Automator keeps running and waits.
3. Write Format A as a JSON object mapping keys to non-empty lists of time ranges:
   - Ordinary keys: single weekdays `mon`...`sun`, day spans `mon-fri` (including week-wrapping spans such as `sat-mon`), and `all`. Day names are case-insensitive.
   - Ranges: `HH:MM-HH:MM` or `HH:MM:SS-HH:MM:SS`; both ends of a range use the same precision. Start is inside, end is outside. Ranges may cross midnight; the part after midnight belongs to the day the range began. Overlapping ranges simply add up.

### Step 8 - Add Special Dates and holidays

1. Add a JSON object key naming one local calendar date.
2. Use any of these forms:
   - Numeric forms are day-first: `D/M`, `D-M`, `D/M/YYYY`, `D-M-YYYY`; separators must agree; day and month have one or two digits; a year has four.
   - English month names (full or three-letter) may come before or after the day, with an optional correct ordinal and optional comma before the four-digit year.
   - Case is ignored, outside whitespace is trimmed, runs of spaces between words are allowed.
   - The literal `N|nov 16` is a case-insensitive alias for `nov 16`.
   - Accepted examples: `16 nov`, `16/11`, `16-11`, `16/11/2026`, `16 November 2026`, `November 16th, 2026`, `N|nov 16`.
3. Avoid rejected forms: impossible dates, yearless `29 Feb` (explicit `29/02/2028` is valid), wrong ordinals (`2th`), ISO ordering (`2026-11-16`), two-digit years, unknown aliases, trailing text, date lists/ranges, repeated Special Date keys, and two different spellings of the same yearless month/day or the same explicit date (the error names the keys).
4. Know the year rules: a yearless date's next occurrence is this year if the date is today or later (all of today), otherwise next year; it recurs every year while left in the file. An explicit year never rolls, even if past. An explicit key and a matching yearless key may coexist; the explicit one wins that year.
5. Know what a Special Date changes: its hours replace all ordinary starts on that date, including `all`, and suppress every incoming overnight tail, including a tail from another Special Date. An empty list (`"holiday": []`) is a Holiday Closure: no allowed time that day and no outgoing range. Date-only files are valid; unlisted dates have no starts unless ordinary rules cover them.
6. Know the midnight rules: a crossing range into an ordinary date continues. If the next date has an override, the tail is clipped at midnight. Among overlapping surviving ranges, the earliest actual start owns the Recording Day. Outside effective ranges the Recording Day is the plain local calendar date.
7. Test with this example:

```json
{
  "mon-fri": ["08:00-17:00"],
  "sat":     ["10:00-12:30", "13:30-18:00"],
  "all":     ["22:00-02:00"],
  "16 nov":  ["22:00-02:00"],
  "25 December": [],
  "31/12/2026": ["10:00-14:00"]
}
```

### Step 9 - Check overnight and Recording Day behavior

1. Remember a range that crosses midnight belongs to the day it started.
2. Trace the example: a start at 00:30 on 17 November inside `"16 nov": ["22:00-02:00"]` belongs to 16 November: its Day Folder and participant Clip name use the 16th, while the identity CSV start timestamp truthfully says the 17th.
3. Trace the closure: a `17 nov: []` closure clips the 16th's tail at midnight, so a start at 00:30 on the 17th is outside the range and files under the plain calendar date (17th).
4. Know the latch: Recording Day is latched at each start; an edit never moves an open Clip, which stays in its original folder until a new start chooses the next day.

### Step 10 - Know who follows the Schedule

| Consumer | How it uses the effective Schedule |
|---|---|
| Automator window work and launch look-ahead | Follows Allowed Periods; near the end of a range it waits instead of launching Telegram just to close it seconds later. |
| Screen broadcast | Starts at the first check inside an Allowed Period; stops when the period ends. |
| Follow-schedule screen recording | Records only inside Allowed Periods and rolls at period boundaries. Long-living ignores the Schedule for *when* to record; `RECORD_MODE=off` never records. |
| List Recorder | Reads the Schedule **only** to name the Recording Day. It does not use Allowed Periods to admit or stop people. |
| Schedule Processing Gate | Cleans only while the clock is outside effective Allowed Periods; with no Schedule file the clock reads as always inside, so it holds. An outside gate alone never creates a cleanup offer. |
| Automatic cleanup trigger | Under Follow-schedule, offers a Recording Day once when the clock leaves its latest effective range end after an observed allowed period. |
| Planned Windows reboot | Uses the same effective Schedule, including dated rules and overnight tails. For reboot only, a bad/unreadable current Schedule file vetoes the request even when ordinary work keeps using the last good version. A missing Schedule is valid and always allowed, so reboot then needs the inside-period opt-in. |

A Holiday Closure uses normal Shutdown/Suspend and the existing order and guards for stopping broadcast and Follow-schedule recording. It does **not** exit or reboot the Automator, override the Broadcast Switch, or stop Long-living recording or List Recording.

### Step 11 - Handle Schedule edits and errors

1. Know the malformed forms: an empty ordinary list, an empty object, `null`, malformed hours, wrong types, and bad keys are invalid.
2. Check startup behavior: a broken file at startup refuses Automator startup (including `--check-obs`).
3. Check live behavior: a malformed live edit keeps the last good Schedule with its original date rules and logs the error; a missing file drops the Schedule.
4. Check a separately started List Recorder: without a last-good Schedule it uses the calendar date and still records.

## 4. Broadcast and recording

Do these steps in order for the feature you need.

### Part A - Broadcast through OBS

#### Step 1 - Prepare OBS once by hand

1. Enable OBS's **WebSocket server**.
2. Set a WebSocket **password**.
3. Fill in OBS's stream destination and stream key inside OBS. The Automator never reads, writes, prints or logs the stream key.
4. Start OBS and the Automator at the **same privilege level** (both normal or both administrator). Windows blocks a normal program from driving an elevated one; `--check-obs` reports the silence.

#### Step 2 - Put the OBS connection in `.env`

1. Set `BROADCAST_OBS_HOST`, `BROADCAST_OBS_PORT`, `BROADCAST_OBS_PASSWORD` to match OBS.
2. Set `BROADCAST_OBS_PATH` if OBS is not at the default location.
3. Never put a real password in a file you commit, a task argument, or a diagnostic.

#### Step 3 - Turn broadcasting on

1. Set `BROADCAST_ENABLED=true`. This is the only broadcast switch.
2. With it **off (default)**: the Automator opens no OBS, stops any stream already running and closes OBS once so nothing keeps sending your screen, and does not record `RECORD_STREAM_URL` (there is no outgoing stream). List Recordings continue.
3. With it **on**: inside an Allowed Period the stream goes live at the first check, before the windows are placed. When the period ends the stream is stopped and OBS is left open and idle. On Ctrl+C the stream stops and OBS closes. With no `schedule.json` every moment is allowed.
4. Know that the Automator opens OBS once at startup folded to the tray, even outside allowed hours, so it is ready. A missing OBS program is logged once and broadcasting stays off for that run while the window job continues. The OBS password is trimmed and never printed; the OBS client library's own logger is silenced because it would log the password at INFO.

#### Step 4 - Check readiness before going live

1. Run `main.py --check-obs` (section 2, step 9). It is the read-only readiness check. It never opens OBS, never starts/stops a stream, and never touches windows or the screen.

#### Step 5 - Know the quiet facts and limits

- OBS closed by you is reopened at the next check, at most three reopenings per Allowed Period (the Restart Budget), counted fresh each period.
- OBS that refuses, times out or rejects the password is considered silent for about two minutes, then killed and reopened, also counted in that budget; when spent, the Automator stops killing OBS until the next period.
- A dropped stream is restarted at the next check (one warning, one recovery line). A start refused by the stream site is retried quietly forever without spending budget; OBS's own log holds the site's reason.
- While OBS is silent, each check waits up to three seconds for its answer.

### Part B - Screen recording inside the Automator

#### Step 1 - Make sure there is an outgoing stream

1. Set `BROADCAST_ENABLED=true` and `RECORD_STREAM_URL` to the stream address.
2. Know that a missing recorder program, wrong/empty address, or failed start is logged and retried; the window job keeps running. A dry run never records. Recording survives Telegram Recovery and Click Retry.

#### Step 2 - Choose the recording mode

| `RECORD_MODE` | Behavior |
|---|---|
| `off` (default) | Never records. |
| `long-living` | Records day and night, including outside allowed hours and during Suspend. The Schedule only names the Recording Day. |
| `follow-schedule` | Records only inside Allowed Periods; closes at period end and opens a fresh Clip at the next period. With no Schedule it records 24/7. |

#### Step 3 - Tune Clip length, reconnects and disk guards

1. Set `RECORD_CLIP_SECONDS` (default 7200 s) and `RECORD_RECONNECT_SECONDS` (default 5 s).
2. Set `RECORD_DISK_WARN_GB` (default 10 GB) and `RECORD_DISK_STOP_GB` (default 2 GB). Both stop must be below the warn level or both fall back to defaults.
3. Know the disk behavior: under warn, log one warning and continue; under stop, stop recording until free space returns to the warning level. Never deletes a Clip. `IGNORE_DISK_CONSTRAINTS=true` bypasses every free-space guard in the Automator, List Recorder and Daily Cleanup; use with care because the drive can fill completely.

#### Step 4 - Know the Clip layout and writer behavior

- Screen Clips are named by the moment they started, e.g. `20261019_140000.mp4`, and sit at the top of their Day Folder: `D:\Recordings\Clips-20261019\20261019_140000.mp4` when `FOLDER_PREFIX=Clips`. The date is the Recording Day, which may be yesterday after midnight inside a crossing range.
- Before a start, the recorder reads the stream playlist to find the newest segment that really exists and starts just behind it. If it cannot read in time, it starts at a safe default position and logs that.
- Fragmented-output flags are always passed to the writer, so a force-killed Clip remains playable rather than unreadable.
- The log names the Clip currently being written once per new Clip. The recorder's own words are read quietly in the background: useful lines (stream opened, details, output created, ready line) appear at normal level and per-segment chatter only at `LOG_LEVEL=DEBUG`. If the recorder stops on its own, its last twenty lines are logged as a warning so the failure explains itself; a normal stop never dumps those lines.

#### Step 5 - Know when automatic cleanup is offered

1. When a Recording Day's recording ends, the Automator launches `daily_cleanup.py` on that one Day Folder and never waits on it.
2. Under Follow-schedule that moment is leaving the day's latest effective range end after an observed allowed period (an early gap does not offer, a midnight-clipped tail offers the prior day, a reload removing all effective ranges clears the observation without inventing an offer, continuous overlap does not offer, and starting outside does not catch up).
3. Under Long-living, or with no Schedule under Follow-schedule, it fires when the clock crosses `CLEANUP_TIME` (default `04:00`) and only if the Day Folder exists.
4. One run offers each day at most once, never sweeps older days, and never retries a failed automatic run: one log line, and hand running is the recovery. Ctrl+C stops the cleanup child.

### Part C - List Recording

#### Step 1 - Make the Stream List available

1. Know the inputs: `STREAMS_URL` (default `http://127.0.0.1:8479/`) returns a JSON array of people; each carries an exact trimmed `username`, a `stream` address, and optionally `telegram_user_id`.
2. Set `STREAMS_FFMPEG_PATH` to the recorder program if needed. A missing recorder program stops the List Recorder with exit code 1; other faults are logged and the loop continues. Ctrl+C closes every open Clip and returns 0.

#### Step 2 - Turn on supervision or run by hand

1. Set `RECORD_LIST_ENABLED=true` if the Automator should manage the List Recorder. With the switch on, the Automator adopts a leftover List Recorder at startup, starts one if none exists, restarts it ten seconds after any death, and stops it on quit.
2. With the switch off it never looks for, adopts, starts or stops one. Running it by hand works either way.

#### Step 3 - Know where Clips land

1. Check the path rule: inside `RECORDINGS_DIR` in the latched Recording Day's Day Folder, each person in a Person Folder named by their Clean Name.
2. Know the naming: Clean Name replaces Windows-unsafe characters and spaces with underscores, adds `_2`, `_3` on a cleaned-name clash, and keeps the person's own spelling. Clip name: `<Clean Name>_<YYYYMMDD>_<HHMMSS>.mp4`, e.g. `Clips-20261025\Alif_Naim\Alif_Naim_20261025_143000.mp4`.

#### Step 4 - Tune rolling, departure, retry and disk rules

1. Set `STREAMS_CLIP_SECONDS` (default 900 s) and `STREAMS_POLL_SECONDS` (default 5 s).
2. Know departure: missing from one Stream List reply does nothing; missing from two replies in a row (Absence Grace) stops their Clip normally. A failed list read stops nothing.
3. Set retry rules: `STREAMS_RECONNECT_SECONDS` (default 5 s) waits before each reconnect; `STREAMS_RETRY_LIMIT` (default 2) then marks the person Given Up while they stay listed. A reconnected stream lasting `STREAMS_RETRY_RESET_SECONDS` (default 120 s) restores the retry attempts. A changed stream address starts a new attempt.
4. Set disk levels: `STREAMS_DISK_WARN_GB` (default 10), `STREAMS_DISK_STOP_GB` (default 2); under stop everyone stops and restarts when space returns to warning, including a Given Up person. `IGNORE_DISK_CONSTRAINTS` bypasses it. No Clip is ever deleted by the recorder.
5. Know there is no Schedule gate: List Recording records at 3 a.m. as happily as at noon. It reads `schedule.json` only to answer the Recording Day. Its log is `record_streams.log`; it never writes `telegram_monitor.log`.

#### Step 5 - Understand exact-name ownership and Publisher ID

1. Keep two ideas apart:
   - **Exact publisher username owns recording state and paths.** The trimmed exact username keeps its case (no Unicode normalization) and owns its absence grace, retry count, recording state and folder claim. `Ada` and `ada` are two different people even at one stream address: each has independent state and retries, a case-only change is a departure plus arrival, and neither transfers a claim or folder. The Clean Name still determines the folder path. A rename is a new arrival; the old name follows normal absence. Two paths may briefly record independently if each is safe, while a Windows path alias remains held.
   - **Publisher ID is evidence only.** `telegram_user_id` from the Stream List is a nullable JSON string of canonical ASCII decimal digits `1`-`1099511627775`. Missing or null means unknown; the recorder never infers an ID from the URL (including `-1`), folder, alias or chat/peer ID. Leading zeroes, whitespace, signs, non-ASCII digits, JSON numbers/booleans and out-of-range values make that item ineligible and are reported only by position and safe reason. When the exact name can still be read, its last good state is kept and the malformed row alone does not advance its two-reply absence grace. A known ID is never put in a media filename, never transfers a claim, never adopts an unclaimed old folder, and never backfills old media.
2. Know the duplicate rules: within one reply, the first usable row for an exact name wins; later compatible duplicates do not supply a new address or fill a missing ID. Two usable rows asserting different known IDs for one exact name hold that name and gracefully close its active child; unrelated rows proceed. Before an ID-bearing child writes, its known ID is durably reserved/checked against the exact name and latched day under the per-day claim lock. A conflicting known ID for that name/day holds starts and closes an implicated active child; a new day with a safe claim is independent. This association is a veto, never proof of ownership. Unknown never borrows a saved ID for policy or CSV. A usable, allowed change from known to unknown (or the reverse) closes the old child and starts a new observation if starts are permitted; a presence-only change does not restore an exhausted Retry Limit.
3. Know the claims: before writing, a durable claim in hidden `.list_recorder_claims` (outside the recyclable Person Folder) ties exact username, Clean Name and Person Folder for that day, and reserves the first Clip filename. An existing valid claim wins; otherwise first successful claim in Stream List order gets the slot. A pre-existing unclaimed folder from an older version, wrong spelling, replaced folder or incomplete claim holds that one person and is reported; it is not renamed, adopted or suffixed around. Cleanup can still verify exact-name Clips in that folder.

#### Step 6 - Read the recording identity CSV

1. Find one fixed UTF-8 CSV at the top of the actual Day Folder: `recording-identity.csv`. Header:

   ```text
   recording_date,started_at,telegram_user_id,username,first_clip
   ```

2. Read an example row:

   ```csv
   2026-11-16,2026-11-17T00:30:05.123+05:30,123456789,Alif Naim,Alif_Naim/Alif_Naim_20261116_003005.mp4
   ```

3. Know each field: `recording_date` is the latched Recording Day (`YYYY-MM-DD`); `started_at` is the actual local time immediately before that child launched, ISO 8601 with seconds, fractional seconds and UTC offset. A start after midnight may show a different date in the two fields. `telegram_user_id` is canonical text, or blank when unknown. `username` is the exact trimmed username. `first_clip` is the first confirmed Clip's exact path relative to the Day Folder with `/` separators, even if cleanup later moves the Clip.
4. Know when a row appears: only when that attempt first produces its own nonempty Clip, including a short-lived child confirmed during stop/exit. A claim, failed or no-output launch, repeat poll, guessed filename, pre-existing file, or routine split inside one child adds no row. A reconnect, changed address/identity or later return that produces a Clip adds another row. A row proves output began; it does not prove playable footage.
5. Know the durability: confirmed events are kept durably outside the Person Folder under the same per-day serialization and reconciled after interruption. The complete CSV is published through a same-directory atomic replacement after verifying the Day Folder and destination; a locked destination leaves the previous complete CSV and durable events for retry while media work continues. Rows are deduplicated and sorted by start instant then first-Clip path; accepted rows are preserved.
6. Import it into a spreadsheet: open the CSV with all columns set as **Text** (for example Excel Data > From Text/CSV > Transform Data > set every column type to Text; or import into a sheet preformatted as text). This preserves long ID digits and stops spreadsheet software turning a username that looks like a formula into a formula, without changing the recorded username in the file. Do not save edits back over the CSV: cleanup does not edit it, count it as media, use it as a roster, or authorize disposition from it. Only List Recording writes it; screen recording and cleanup do not.

#### Step 7 - Choose and configure the live policy

1. Pick `STREAMS_POLICY_SOURCE`: `off` (default), `local`, or `github`. Policy edits apply live while the List Recorder runs; settings are read once at List Recorder startup.
2. Know off mode: no policy file or cache is read and no policy setting is validated.
3. Know enabled mode: invalid applicable settings hold all new starts and log the setting name safely; unused source-specific settings are ignored.
4. Write one version 1 document:

   ```json
   {
     "version": 1,
     "allow": {
       "usernames": ["Alif*"],
       "telegram_user_ids": ["123456789"]
     },
     "deny": {
       "usernames": ["*_something"],
       "telegram_user_ids": []
     }
   }
   ```

5. Follow the document rules:
   - The complete document is validated as a whole, up to `STREAMS_POLICY_MAX_BYTES` actual bytes checked before parsing (default 65536).
   - Required fields and types at every level: integer version `1`, exactly the `allow` and `deny` objects, and all four arrays of strings.
   - Reject duplicate keys, extra or missing keys, invalid selectors, wrong types, unsupported versions, non-UTF-8/non-JSON and oversize data. Repeated selectors within one array may be collapsed.
   - **Username selectors** must be nonempty and already trimmed. They match the entire exact trimmed username, case-sensitively. `*` matches zero or more characters, `?` matches one Unicode character, and backslash escapes only `*`, `?`, and `\`. Brackets and all other characters are literal. Unknown or dangling escapes reject the document. No path, Clean Name, URL, substring, or numeric-name-as-ID matching.
   - **ID selectors** are one canonical Publisher ID and match exactly. An unknown ID never matches any ID selector.
   - **Precedence:** any deny match on username or ID excludes. Otherwise allow if both allow arrays are empty, or if either field matches an allow selector. A valid empty policy admits everyone otherwise eligible; deny username `*` excludes everyone. Policy cannot bypass path/identity holds, disk protection, applicable schedule rules, ordinary absence, or the Retry Limit.

#### Step 8 - Choose local mode

1. Set `STREAMS_POLICY_SOURCE=local`.
2. Set `STREAMS_POLICY_LOCAL_PATH` to an absolute file path (not a folder) outside the repository.
3. At each refresh the List Recorder reads and validates the complete file; an unchanged valid read renews freshness. Editors should save via same-directory atomic replacement.
4. Know the failure behavior: bad or deleted data keeps the in-process snapshot only during grace; local mode requires a valid local file after restart. There is no automatic switch to GitHub or local on failure.

#### Step 9 - Choose GitHub mode

1. Create a fine-grained, expiring GitHub token with **Contents: read** for that private repository only.
2. Set these required settings:
   - `STREAMS_POLICY_GITHUB_OWNER` and `STREAMS_POLICY_GITHUB_REPO` (each one path component);
   - `STREAMS_POLICY_GITHUB_PATH` (repository-relative using `/`, no empty/`.`/`..` components);
   - `STREAMS_POLICY_GITHUB_REF` (branch or commit);
   - `STREAMS_POLICY_GITHUB_TOKEN` (belongs only in the running account's private local `.env`).
3. Set `STREAMS_POLICY_SOURCE=github`.
4. Know the request: `GET https://api.github.com/repos/{owner}/{repo}/contents/{path}?ref={ref}` with individually encoded components, `Accept: application/vnd.github.raw+json`, pinned `X-GitHub-Api-Version` (default `2026-03-10`), and `Authorization: Bearer`. Redirects are rejected and the token is never sent to another host or placed in a URL, command, repository, cache or log.
5. Know the cache: `If-None-Match` is sent only with a matching validated copy; a bare `304` fails. A valid response stores the validated body, ETag, source identity and UTC confirmation time atomically in the private cache (`STREAMS_POLICY_CACHE_PATH`, default account local app data `tg-ui-automation/stream-policy-cache.json`). The cache is validated on restore; invalid, future or expired cache timestamps are rejected. Bad configuration, bad body, wrong source, malformed cache, timeout, HTTP errors or rate limits never replace or renew valid cached data; retry headers and normal cadence are honored. A cache write failure does not invalidate accepted in-memory data. Restrict the local policy file and GitHub cache to the recorder account and authorized operators only.

#### Step 10 - Check refresh, exclusion and outage behavior

1. Know refresh: refresh starts at List Recorder startup and repeats on cadence independently of Stream List polls, with at most one bounded refresh in flight and without blocking supervision or graceful stop. Accept a complete validated snapshot atomically before cycle reconciliation. Every child launch path (engine reconnect, address replacement, first retry, disk recovery, day roll) rechecks accepted rules and age immediately before launch, even after a slow Stream Check. Policy holds neither consume nor reset failure attempts. Feed unfiltered list observations to Absence Grace.
2. Check active exclusion: close an actively denied child through its normal stop path on the next reconciliation. Use last usable list fields after a failed list poll, or newer usable fields when available. Keep Clips and claims, suppress replacement until prior exit is confirmed, and retry closure on the bounded stop path. Excluding someone is not absence, a schedule exit, or a cleanup offer.
3. Check re-allow: a usable list reply must confirm membership before a fresh child starts for a re-allowed entry. An edit never resets Given Up. An already permitted eligible reconnect during an unreadable list reply can keep ordinary last-good-list behavior while policy remains usable.
4. Check cold start and outage: enabled cold start with no usable policy holds all new starts. A valid read, or a matching valid GitHub `304`, renews freshness. Failures and restored caches pending revalidation are stale; last valid rules remain usable within grace. Age is measured from the last valid confirmation, not the latest error. At age `>= STREAMS_POLICY_MAX_AGE_SECONDS` all new starts are held even between polls, without stopping a running child solely for policy unavailability (routine splits continue). A newly accepted exclusion still stops an active child, and expiry never clears an exclusion into an allow.
5. Check logging: mode, transitions, age and safe reason are logged with repetition coalesced. Bodies, selector values, raw IDs, credentials and raw network error bodies are never logged.

## 5. Cleanup and recovery

Follow these steps to clean one day safely and understand what stays.

### Step 1 - Know how cleanup is triggered

1. Automatic: the Automator hands one finished Day Folder to `daily_cleanup.py` as a child process and never waits on it (see section 4 for the trigger rules). An automatic run covers exactly one day, starts only if that Day Folder exists, never sweeps older days, and is never retried; a failure is one log line and a hand run is recovery. Ctrl+C stops a running cleanup child.
2. Manual: run it on exactly one Day Folder whose name ends in eight digits (the Recording Day), oldest first when catching up.

### Step 2 - Run the readiness check

1. Run:

   ```powershell
   .\.venv\Scripts\python.exe daily_cleanup.py --check-cleanup "D:\Videos\Recordings-20261201\Clips-20260105"
   ```

   (`--check` is the short form; both `--check` and `--check-cleanup` work with or without a Day Folder.)
2. Know what it does: asks whether this machine is ready (recording tool, index-rebuild program and recycle helper, and whether the requested encoder works). It runs a tiny real encode/tool probe and, when given a Day Folder, creates and immediately removes one tiny probe file in that folder to prove writes work. It never touches a Clip, note or recording.
3. Read the exit code: `0` ready, `1` not ready, `2` bad input.
4. For hardware-only readiness, add `--hardware-only` to either alias:

   ```powershell
   .\.venv\Scripts\python.exe daily_cleanup.py --check --hardware-only "D:\Videos\Recordings-20261201\Clips-20260105"
   .\.venv\Scripts\python.exe daily_cleanup.py --check-cleanup --hardware-only
   ```

   The report lists **Hardware eligible** physical devices, **Hardware proved** devices that passed a real encode test, and **Hardware excluded** adapters (virtual/software displays, non-PCI adapters, and backends with no matching physical GPU). With no proved target the check ends with code `1` and changes nothing.

### Step 3 - Run cleanup by hand

1. Run:

   ```powershell
   .\.venv\Scripts\python.exe daily_cleanup.py "D:\Videos\Recordings-20261201\Clips-20260105"
   .\.venv\Scripts\python.exe daily_cleanup.py --encoder libx264 "D:\Videos\Recordings-20261201\Clips-20260105"
   ```

2. Know what a real run prints: messages and a `Day summary` block, writes the same summary into `cleanup-day.txt` inside the Day Folder, and ends with a pass/fail sentence.
3. Read exit codes in PowerShell with `$LASTEXITCODE`:
   - **`0`** the day is complete or check is ready;
   - **`1`** stopped/refused, day unfinished or not ready;
   - **`2`** bad input (not a folder, folder name lacks a day, unknown encoder name, unusable settings/arguments).
4. Know `--encoder NAME`: pins one encoder instead of choosing a ladder. Valid names: `hevc_nvenc`, `hevc_qsv`, `hevc_amf`, `libx265`, `h264_nvenc`, `h264_qsv`, `h264_amf`, `libx264`. Unknown name ends with code `2`; a known encoder that cannot encode on this machine ends with code `1` before touching a Clip and never falls back.

### Step 3A - Use hardware-only cleanup (manual opt-in)

1. Know what it is: `--hardware-only` is a manual flag for one invocation. It requires every **new video encode** to use one proved physical GPU encoder, with no software video encoder fallback. It is not saved in settings, has no environment default, and automatic cleanup never adds it. Remove the flag to return to the usual cleanup behavior. Both readiness aliases `--check` and `--check-cleanup` work with `--hardware-only`, with or without a Day Folder; they change nothing and report hardware readiness only.
2. Run:

   ```powershell
   .\.venv\Scripts\python.exe daily_cleanup.py --hardware-only "D:\Videos\Recordings-20261201\Clips-20260105"
   .\.venv\Scripts\python.exe daily_cleanup.py --hardware-only --encoder hevc_nvenc "D:\Videos\Recordings-20261201\Clips-20260105"
   ```

3. Know the valid hardware pins with `--encoder NAME` under `--hardware-only`: `hevc_nvenc`, `h264_nvenc`, `hevc_amf`, `h264_amf`, `hevc_qsv`, `h264_qsv`. A CPU pin (`libx264`, `libx265`) or an unknown name is refused with exit code `2` before any work. A recognized hardware pin with no usable proved device ends with code `1` before the day note or any Clip is touched, even for a copy-only day.
4. Know eligible and excluded devices: eligible devices are physical PCI GPUs, integrated (iGPU, such as AMD Radeon integrated graphics) or discrete, from NVIDIA (NVENC), AMD (AMF) or Intel (QSV) whose real encode test passes on this machine. Excluded are virtual/software display adapters (for example Parsec or Microsoft Basic Render Driver), non-PCI adapters, display-only duplicate listings of a GPU that is already counted once, and a backend with no matching physical vendor GPU. The check prints the exact eligible, proved and excluded lists.
5. Know scheduling: one exact Clip group stays on one proved device and never mixes targets. Independent groups may run at the same time on different proved devices (for example one group on AMD AMF and another on NVIDIA NVENC). The day note still reports groups in their usual order.
6. Know what CPU work is still allowed: decoding, filters, picture and sound measurements, audio encoding, copying an unchanged picture and joining copies are normal CPU/tool work. Only a new video encode must use the proved GPU target.
7. Know failure and unfinished outcomes: if hardware is unavailable, a target fails, or a group stops before publication, the group stays unfinished with every Original kept, the day is not marked complete, and the command ends with exit code `1`. Independent safe groups may already have finished and earlier published files stand. A later run can finish what is left. An already completed group is never rebuilt or rewritten.
8. Know the exit codes: `0` complete or ready, `1` stopped/refused/unfinished or not ready, `2` bad input or bad/CPU encoder pin under `--hardware-only`.
9. Know what is not yet live-verified: Intel QSV hardware and pairs of identical-model physical GPUs. The live two-adapter record on this machine covers one AMD AMF adapter and one NVIDIA NVENC adapter; see `docs/verification/18-cleanup-hardware-encoding-live.md`.

### Step 3B - Use ultra-parallel hardware cleanup (manual, reviewed capacity)

1. Know what it is: `--ultra-parallel` is a separate manual Windows mode for one invocation. It does not change normal cleanup, automatic cleanup, `--hardware-only`, `--encoder`, Android or any saved setting. There is no software video fallback in this mode and it never falls back to a software encoder. Remove `--ultra-parallel` to return to the old modes. It never combines with `--hardware-only`, `--check`, `--check-cleanup` or `--encoder`; those combinations end with code `2`. `--merge-leftovers` is accepted only together with `--process`, where it processes leftover Clips and merges them with an already recorded day file into one new day file under the same reviewed limits.
2. Ask for help first. Help prints examples before any hardware probe and writes nothing:

   ```powershell
   .\.venv\Scripts\python.exe daily_cleanup.py --ultra-parallel --help
   ```

3. Identify hardware only. This lists physical adapters, candidate target keys and skip reasons. It says **Identification only - no cleanup started**, does not benchmark, does not inspect a Day Folder, writes no profile and writes no log:

   ```powershell
   .\.venv\Scripts\python.exe daily_cleanup.py --ultra-parallel
   ```

4. Measure disposable samples. This runs a bounded benchmark on generated sample media only, writes a proposed capacity profile and prints the comparison, requested limits and a review ID. It never measures or processes your recordings. The profile is stored in `cleanup-capacity\NAME\` inside this project folder (`default` is used when `--capacity-profile` is omitted). Repeat the command to refresh an old or changed measurement; refresh never keeps an old approval:

   ```powershell
   .\.venv\Scripts\python.exe daily_cleanup.py --ultra-parallel --measure-capacity --capacity-profile my-gpu
   ```

   To measure a specific tested vector (for example two encodes of the same target, or two adapters together), add one or more `--trial TARGET=COUNT` arguments using the target keys from identification. One trial entry automatically covers all three Day Box orientations (wide, portrait and square) for that adapter/encoder. The measurement uses short 30-second burst clips, matching typical Clip length, and the report shows the proved parallelism averaged across the Day Box recipes. A measured pass at two means "at least two under these tested conditions", never a machine maximum or a promise of a speedup.

5. Optionally edit `policy.json` and run the read-only review. `policy.json` is the only editable file; never edit the evidence file, `measurement_id` or `evidence_digest`. The request is a short human-readable list of limit rows, one per adapter/encoder/output-picture combination. Each row has a friendly adapter name, the stable `adapter_id`, encoder, output picture size (`WIDTHxHEIGHT`) and `slots`. The total limit and each adapter limit are calculated automatically from those rows. Source recordings can have any aspect ratio; they are normalized into the day's selected output box, whose size comes from `LONGEST_SIDE` and `SHORTEST_SIDE`. Zero disables a row; an all-zero plan is a hold and never authorizes processing. Each row and the calculated total accept up to 128 slots (a larger number is refused as malformed); real processing still needs a measurement that jointly proved the requested counts. A realistic edit of the requested section is:

   ```json
   "requested": {
     "limits": [
       {
         "adapter": "AMD Radeon(TM) 660M",
         "adapter_id": "pci-2e034031d045ffd945ca7fe71707aa6bb79d012508174221ed0064519f0bc2db",
         "encoder": "hevc_amf",
         "picture": "1280x720",
         "slots": 1
       },
       {
         "adapter": "NVIDIA GeForce RTX 3050 Laptop GPU",
         "adapter_id": "pci-68a45cf1fe2ba4bd6c37c8fa6a86bf76b5db5c920fa7c6e3ff7eb74a975288bd",
         "encoder": "hevc_nvenc",
         "picture": "1280x720",
         "slots": 1
       }
     ]
   }
   ```

   The review is optional when you already have the review ID for that exact request, and useful after an edit. It changes nothing and is the only way to see the new review ID after an edit:

   ```powershell
   .\.venv\Scripts\python.exe daily_cleanup.py --ultra-parallel --review-capacity --capacity-profile my-gpu
   ```

   Editing a real slot count or refreshing the measurement invalidates the old approval. Formatting and explicit zero entries do not. An unsupported request is refused with a clear reason; it is never silently clamped.

6. Approve that exact review ID once. Approval records your review of those exact limits and evidence, writes a receipt, touches no Day Folder and starts nothing:

   ```powershell
   .\.venv\Scripts\python.exe daily_cleanup.py --ultra-parallel --approve-capacity REVIEW_ID --capacity-profile my-gpu
   ```

7. Process one chosen Day Folder explicitly. The processing command checks the identification gate first: valid readable files, matching current approval, positive jointly proved limits, compatible machine and fresh serial binding of every enabled target, before it looks at the Day Folder. It never measures, approves or falls back to software video on its own:

   ```powershell
   .\.venv\Scripts\python.exe daily_cleanup.py --ultra-parallel --process --capacity-profile my-gpu "D:\Videos\Recordings-20261201\Clips-20260105"
   ```

   To merge leftover Clips beside an already recorded day file while using the same reviewed capacity limits, add `--merge-leftovers` to this `--process` command:

   ```powershell
   .\.venv\Scripts\python.exe daily_cleanup.py --ultra-parallel --process --merge-leftovers --capacity-profile my-gpu "D:\Videos\Recordings-20261201\Clips-20260105"
   ```

8. Know the difference between the identification gate and the Processing Gate. The identification gate checks capacity files, approval and fresh hardware binding; it does not check whether recordings are running. The separate Processing Gate still decides when cleanup work may proceed under the schedule/recording rule. Approval does not disable the Processing Gate, recording safety or the disk floor; it never unlocks them. If recordings are active, the gate holds new work; a safe admitted cohort may finish and then a fresh light interval is required.
9. Know what the run does and reports: eligible groups from the whole day enter one bounded queue. Each group is worked in private scratch inside the day, joined in source order, proved, moved to its final name, proved again, recorded in the day note, and only then are authorized Originals recycled. A short group can finish and publish while a longer group is still working. The summary separates "Identification only", "ready without processing" (measurement/review/approval), "finished", "published; disposal pending" and "unfinished". Exit codes: `0` ready or finished, `1` hold/unfinished/not approved/pending, `2` malformed command or invalid capacity file.
10. Know unsupported recipes and busy hardware. A target covers only its exact physical adapter, encoder, Day Box recipe and binding. A different Box or a special picture-writing repair without measured coverage stays unfinished with its Originals kept; a copy-only group can still finish. If another program makes an encoder busy, fresh grants in that adapter or shared domain close, healthy children finish, unrelated work continues, and after a 10-second cooldown one counted trial may continue at a lower ceiling. Repeat refusal or lost binding parks that domain for this run. A busy device is not a damaged Clip and never causes a silent switch to another adapter or software.
11. Know pending disposal. If a final file has passed proof, been moved to its final name and recorded, but recycling an Original or folder is blocked, the result stays published and the summary says disposal pending. A later run can retry the authorized disposal after fresh proof; it never rebuilds or discards the proved final file.
12. See the full step-by-step guide and live evidence in `docs/verification/19-live-gpu-and-operator-guide.md`. Not live-verified here: Intel QSV, identical-model GPU pairs, and unsupported Day Box recipes beyond those recorded in that guide; treat them as unverified until measured on the machine.

### Step 4 - Satisfy the Processing Gate

Before touching a Clip, and again between people, the cleanup asks the Processing Gate whether it may begin and may keep going.

| `CLEANUP_GATE` | Rule |
|---|---|
| `count` (default) | Start/resume only while fewer recordings than `CLEANUP_GATE_COUNT` are running. Count every recorder child of both kinds (screen and List Recordings); the cleanup's own work never counts. `0` means never begin. |
| `schedule` | Process only while the clock is outside every effective Allowed Period, including Special Dates. With no Schedule file the clock reads as always inside, so it always holds. |
| `off` | No gate; processing runs unguarded (the hand-run force path). |

1. Set `CLEANUP_GATE_SETTLE_SECONDS` (default 30): how long the rule must stay light, with no hostile or unreadable reading, before work begins or resumes; `0` begins immediately.
2. Set `CLEANUP_GATE_POLL_SECONDS` (default 30, minimum 1): how often facts are re-read while working or holding.
3. Know the mid-run rule: if the gate turns hostile while a person's Current Day File is being built, that person's whole day is finished first and only then does processing hold. A hold only waits: it never gives a day up and never creates an offer or retry. A Schedule gate being outside hours does not by itself trigger a cleanup.

### Step 5 - Check disk room and growth

1. Know disk room: before touching anything, cleanup asks for twice the real size of that day's Clips while keeping `STREAMS_DISK_WARN_GB` clear for recording. After a read-only survey names damaged Clips that need a repair copy, it asks again with twice the Clips plus the real size of exactly the Clips that will get a copy.
2. If there is not enough room, the day is left exactly as it was, reported, and handed to a later run. If the disk fills mid-run, it stops at once, removes only its own half-written scratch, and keeps people already finished finished. `IGNORE_DISK_CONSTRAINTS=true` bypasses these checks.
3. Know growth and settling: a Clip whose size is still changing is never touched. Cleanup waits up to two hours (7200 s) for it to settle; if it does not, the day stops unfinished and reported. Leftover stale scratch older than one hour is the cleanup's own and may be removed. Tool runs are bounded and watched; a silent tool or missing rebuild program is a machine fault that leaves the person untouched and may be retried.

### Step 6 - Know the folder layout and output

```text
D:\Videos\Recordings-20261201\
    Clips-20260105\                 <- Day Folder
        cleanup-day.txt             <- day note and summary
        cleanup-recovery.json       <- optional operator Recovery Record
        recording-identity.csv      <- List Recorder journal; ignored by cleanup
        Alice\                      <- Person Folder while work is open
            Alice_20260105_231500.mp4
            Alice_20260105_234500.mp4
        Bob\...
        20260105_231500.mp4         <- screen Clips, top level
        Alice_20260105_231500.mp4   <- finished person day file at the top
```

1. Know the grouping: cleanup groups eligible direct Originals by the **exact written Clean Name and Recording Day parsed from the Clip filename**, across safe ordinary Person Folders. The containing folder name is not authority; a paper folder named `Bob` can hold `Alice`'s Clips, and a case-only or similar spelling is a different exact group. A wrong day is left and reported, never moved across days. Screen/nameless/unparseable Clips and unrelated files keep their existing handling. Hold a group with ambiguous Original/output roles, duplicate same start/basename, or linked/aliased inputs; never deduplicate by bytes. Order by parsed start and use existing first-unit output naming. Cleanup never creates a new recorder Person Folder to stage work.
2. Know the Day Box: chosen once from picture shapes surveyed before writing: wide (`LONGEST_SIDE` x `SHORTEST_SIDE`, default 1280x720) for a wide day, portrait reversed for a portrait day, square (`LONGEST_SIDE` x `LONGEST_SIDE`) when shapes mix or a shape cannot be read. A single-format day is **stretched** to fill the box; a mixed/unreadable-shape day is **fitted with black bars**. A picture already exactly the box is unchanged.
3. Know the encoding: output is 30 pictures per second, AAC stereo sound, MP4. Picture is **H.265 first** through the hardware/software ladder (`hevc_nvenc`, `hevc_qsv`, `hevc_amf`, `libx265`), falling back to H.264 (`h264_nvenc`, `h264_qsv`, `h264_amf`, `libx264`) only when no H.265 rung works. One day file is one codec and one encoder for the whole run. A single Clip's picture is copied untouched only when it is already exactly the Day Box; otherwise it is rebuilt into the box.
4. Know bitrate settings: `VIDEO_BITRATE` sets an average target (`800k`, `1500k`, `4M`) and `VIDEO_MAXRATE` sets a ceiling with buffer twice its value (default `1000k`). Invalid values warn and fall back to encoder defaults. If `VIDEO_BITRATE` is above `VIDEO_MAXRATE`, the ceiling is raised with a warning. Once either is set, processor encoders also obey the ceiling; an explicit target replaces their quality number.
5. Know the final name and disposition: finished day file name is `<Clean Name>_<YYYYMMDD>_<HHMMSS>.mp4`, where `HHMMSS` is that person's first start time. It is moved to the top of the Day Folder, opened and decoded again under its final name, recorded in the day note, and only then are eligible Originals recycled and the emptied Person Folder sent to the recycle bin. Cleanup never hard-deletes an Original and never empties the recycle bin.
6. Know the playback note: H.265 files need Microsoft's **HEVC Video Extension** for Explorer thumbnails and the built-in Windows players; other players open them normally. The H.264 fallback or an untouched copied picture is ordinary H.264.

### Step 7 - Understand picture-first proof and sound correction

Windows cleanup keeps only proved picture. It preserves required picture sequence/interval, native and converted count/coverage, Day Box/shape, time accounting, decode, join and final-name checks.

1. Know the sound end bands: `sound end - picture end` is rounded once to integer microseconds, ties to even. No early end is allowed for native Fixed Copy (F4) or single-file D4. Up to 33,334 microseconds early is allowed for re-timed F4 and joined D4. A late end passes quietly through 21,333 microseconds, adds a note through 50,000 microseconds, and fails above that. Bands are never widened.
2. Know the render-free check first: when an eligible sound-end refusal occurs, the existing exact read-only check runs first. If required checks pass, the same bytes are kept with no write. Failed tool reads, missing picture end or any other refusal hold the group.
3. Know the corroborated source-range proof: for a refusal specifically on decoded sample coverage or a packet/declaration boundary, a Windows-only proof may read the complete selected source stream's effective presentation timing and decoded frame/sample counts, plus an independent clean normalized sample read with coverage and rate conversion accounted for. It uses exact integer timestamps/fractions, reconciles edit/discard/priming/time-base rounding/nonzero origin once, proves the first kept sample and a contiguous real run through the picture end or an independently proved earlier end, and corroborates overlap with the baseline using decoded coverage, level and content. It requires positive evidence explaining the disagreement or proving the contradicted declaration does not describe the needed samples. Header duration, last packet in file order, generic EOF, sample count alone, or taking the smaller extent is insufficient. Unexplained holes, missing intervals, unknown origin, contradiction, incomplete read, failed overlap/content corroboration or tool fault hold without writing.
4. Know the one correction budget: for proved picture end `P`, first kept normalized sample time `O`, and rate `R`, the plan fits `ceil((P - O) x R)` sample slots when positive. It keeps every proved real sample starting before `P`, discards only those starting at or after `P`, and fills only the proved short tail with silence (the final sample may straddle `P` by less than one sample period). Sound never sets the picture length, adds recovered picture time or supplies Missing Time. Only a materially changed proved plan earns one replacement in owned scratch, shared across F4 and single-file D4; normalize admitted Original sound once and copy staged picture unchanged. Independently prove identical ordered picture payloads/intervals, clean sound/start/coverage/content, only the planned tail change, and all checks. An equivalent plan, failed replacement or unavailable proof ends escalation with no second try that run. One refused constituent blocks a join; earlier successful copies stay diagnostic. Exact joined D4 stays read-only; no final-join rewrite and no final-join rewrite fallback.
5. Know what the report says: sound escalation reports stage, route, source and final path, no-write pass, pre-write refusal cause, attempted/failed write, or verified repair with before/after endpoints and origin/trim/pad. Normal passing outputs and healthy paths are unchanged.

### Step 8 - Understand pictureless inputs, Empty Clips and proved stubs

| Input evidence | Windows cleanup outcome |
|---|---|
| Verified picture (including recoverable damaged picture pieces) | Keep real picture through the healing ladder and all applicable checks. A proved-no-picture path never skips recoverable picture. |
| Proved no recoverable picture, with real sound or other payload | Omit from the day result and retain/report the exact Original as a protected pictureless Clip (`PICTURELESS`). No black picture is built over saved sound and there is no Windows sound-only result. If all inputs settle without picture, record a Settled Day without output. No Missing Time without evidence of lost recorded picture. |
| Proved payload-free stub | Zero-byte unchanged files need a completed no-media refusal read plus physical EOF. Nonzero files (up to 4 KiB) need a complete bounded read, a specific completed corrupt-container/premature-EOF refusal, and structural proof every byte is empty or incomplete recorder MP4 metadata with no payload, unknown bytes or possible fragment/sample data. A 36-byte size or an EOF message alone never qualifies. Never counts as Missing Time; reported separately as `STUB`. |
| Existing Empty Clip | A Clip holding a picture that is black and frozen over silence. Omit it, count no Missing Time; with `CLEANUP_EMPTY_CLIPS=drop` it is left out and can be recycled with the day's Originals; `keep` restores the older behavior of riding it into the day. |
| Truly LOST Original or undecided read | Keep other truly lost Originals under existing rules and report independently proved Missing Time for picture only. A tool/filesystem fault, incomplete or uncertain read, file still growing, or unknown payload is undecided and blocks that group. It is never automatic loss or omission. |

1. Know stub recycling: a verified stub is recycled only after final-name proof and recorded success, or after recording a no-output Settled Day when every input conclusively settled. A stub beside unresolved work stays. Every later move re-proves the stub (path marks and absent files prove nothing).
2. Know Settled Day: a day with no day file because every Clip was conclusively empty, pictureless, stub or lost is finished rather than unfinished. The Originals are kept except stubs eligible under the exception above; the note and summary say settled, never healed, and summary lines show `Settled days:`, `Settled Originals kept:`, `Confirmed stubs:`, `Pending Originals:` and `Exact groups:` separately.
3. Know the Android difference: the separate Android cleanup keeps its own settings and behavior, including its `CLEANUP_PICTURELESS_DAY_FILE` and recovery-receipt contract. Nothing in Windows picture-first behavior changes Android or the legacy tools.

### Step 9 - Know existing results, collisions and disposition

1. Resolve existing result claims first: protect already recorded verified top-level results without wholesale reread/rebuild; never produce a second result for the exact same group. Old `SKIPPED`, `PROMOTED`, `COMPLETE`, same time, old folder name, similar spelling or surviving subset alone never covers an Original. Unrecorded adoption needs the exact expected final name, proof against the whole current pending set (picture/time), and fresh exact final-name sound proof. Verified legacy in-folder promotion and exact operator Recovery Records remain honored. Added Clips beside a recorded result stay pending (unless a manual `--merge-leftovers` run is used); altered Originals fail identity proof. No automatic Windows archive recovery ledger is added.
2. Hold unproved coverage: hold groups with unproved exact-group coverage, competing result claims, or specific historical mixed-coverage indications. A legacy result tied to a mixed source without reliable exclusion evidence can implicate both exact groups; exact exclusion proof lets an independent foreign-name group with no result proceed. A case variant, similar time or enclosing folder alone is not overlap. Never rename, overwrite or move a previous result to manufacture a slot.
3. Check real Windows slots: check actual destination slots independently of exact group identity, including case aliases, redirects/junctions, late occupants and actual parents. If two planned files reach one physical slot, hold both before publication. If occupied with no exact recovery path, hold that group. Distinct full filenames may coexist when storage permits. Publish without replacement and revalidate paths/identities; on read-back failure roll back only the positively identified file created by this operation into available owned scratch. Record success durably only after proof under the final name.
4. Dispose and close folders: recycle eligible unchanged Originals by exact physical path only after recorded success (or the explicit settled-stub exception). Never move a changed, linked, inaccessible, unverified or actively written file. Revisit each affected physical Person Folder once: freshly enumerate every entry including hidden/unknown files, verify the same safe directory is truly empty and not active or reserved for recording, then recycle the folder. A group spanning two folders can clear both; a folder with any remaining entries stays and is named. An incomplete move is pending, not inferred from absence. Report exact paths/reasons and confirmed file/folder recycle counts.

### Step 10 - Handle crashes, stray files and leftovers

1. Top-level day file the note does not name (`CLEANUP_STRAY_DAY_FILE`, default `adopt`): `adopt` proves the file against the Clips still in the Person Folder - exact expected final name, picture count, pictures' length, and sound ending with those pictures (with Empty/omitted/stub rules applied) - and records it in the same run; failing any proof leaves it exactly as found and names why. `park-and-rebuild` moves it aside as owned scratch and rebuilds from the Originals. Differently cased files are another spelling's and never adopted.
2. Originals left after the note recorded a result (`CLEANUP_LEFTOVER_ORIGINALS`, default `finish`): prove them against the recorded day file at the top (picture count, pictures' length, sound ending). If they agree, recycle them and the emptied folder in the same run; a second batch or mismatch stays untouched and is reported. `report-only` touches nothing.
3. Manual merge recovery (`--merge-leftovers`, one invocation only, no saved setting): for a person whose recorded day file is already at the top and whose folder still holds pending Clips, process those leftover Clips normally and then merge them with the recorded day file into one new day file in filename timestamp order (earliest first). The old day file stays untouched until the new file passes its final proof, then it is recycled with the leftover Originals and the old day mark is replaced in the note. It works together with `--encoder NAME`, `--hardware-only`, and `--ultra-parallel --process`.
4. Thin day (`CLEANUP_THIN_DAYS`, default `keep-going`): builds the day from whatever was kept and states how much survived; `refuse-thin` leaves a day keeping less than half unwritten and unfinished.

### Step 11 - Use a Recovery Record only when needed

Normal cleanup never writes or needs `cleanup-recovery.json`. Use it only when you have separately verified which finished day file belongs to specific Original Clips and cleanup cannot prove it from the folder, for example an older mixed-case promotion.

1. Confirm it is an ordinary UTF-8 JSON file (not a link or junction) at the top of the Day Folder beside `cleanup-day.txt`, with this shape:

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

2. Check the fields:
   - `version` must be `1`; `receipts` is a list.
   - For each receipt: `token` unique to that record; `person` exact Person Folder spelling; `final_relative` exact top-level filename with no slashes, and the day note must already record that exact name as `FIXED` or `MERGED`; `record_kind` matching that line (`FIXED` or `MERGED`); `final_identity` with whole-number `device`, `inode`, `size`, `mtime_ns` and lowercase 64-character `sha256`, all still matching the file at that final name.
   - `originals` lists only the exact Original Clips the result was verified to come from. `relative_path` is `Person/Clip.mp4` with forward slashes and exact spellings; each identity must still match on disk. An Original may appear only once in the whole file. Malformed files, changed files and duplicates prove nothing; cleanup warns, leaves them in place, and never rewrites the record or any archive file. A record proves only the exact Originals it names, never another Clip/person/folder/later batch/case-only match, and never authorizes adopting, renaming or moving a file. Extra fields are ignored.
3. To print identity fields for a file to paste:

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
   '@ | .\.venv\Scripts\python.exe - "D:\Videos\Recordings-20261201\Clips-20260105\Alice_20260105_231500.mp4"
   ```

### Step 12 - Read the run report and empty the recycle bin

1. Read the summary: it separates people, files fixed/merged/recycled, skipped reasons, healed days, left-out days, settled days, exact group outcomes, folder closeouts, pending Originals, confirmed stubs, settled/protected Originals, files left behind, unfinished people with reasons, and the final complete/not-complete line.
2. Remember: a valid top-level output can coexist with retained, pending or protected files; a prior complete footer cannot hide new pending work. The report and note stay plain text (no color codes). `cleanup.log` holds the detailed trail; `cleanup-day.txt` is the day's durable record.
3. Empty the Windows recycle bin yourself when convenient: recycling does not empty it, so a cleaned day still costs its disk bytes twice until you do. Cleanup never empties it and is never a way to make space immediately.

## 6. One-off legacy work

These two standalone utilities are for old recordings only. Their movement and ownership rules are unchanged by the new Windows cleanup features; they do not use Cleanup's Clip-name grouping, picture-first proof, policy or new CSV. Both refuse to start while a planned reboot handoff is in progress.

### Part A - Move old recordings into Day Folders

1. Point `move_old_recordings.py` at the old save folder; with no argument it uses `RECORDINGS_DIR`:

   ```powershell
   .\.venv\Scripts\python.exe move_old_recordings.py "D:\Recordings"
   .\.venv\Scripts\python.exe move_old_recordings.py --help
   ```

2. Know what it does: each file's day comes from the date in its own name only (no past Schedule replay; two-digit years mean 20xx). Screen and nameless files go to their date's Day Folder top level; an old person folder is split per date. Names are never changed.
3. Know what stays: non-recording files (marker files, logs, unrelated files) stay and are listed in the report. Existing wrong-case or aliased parents are reported and held; an occupied target is held even at the same size or identical bytes (equal size/bytes never proves ownership). It refuses to run while a recording is still growing.
4. Know recovery: before each move it saves a durable operation record in hidden `.move-old-recordings` (exact source/destination paths, physical identity, content, and staged copy when crossing disks). It prefers a non-replacing move; when copying is needed it verifies complete copied bytes then publishes without replacement. A retry resumes only the exact interrupted operation its record proves with source/destination/content still matching; a replaced path, unclaimed target, missing/damaged record preserves files and reports conflicts. It cleans only its own tied staging, never overwrites or re-dates a committed move, and leaves a short report note in the old folder.
5. Read exit codes: `0` done, `1` refused/held conflict, `2` bad input.

### Part B - Sort a shared legacy archive by appearance day

1. Know the job: `sort_legacy_participant_recordings.py` files participant recordings saved together across several days. It works from filenames and folder metadata only (never opens/copies media) and always previews before moving.
2. Preview first:

   ```powershell
   .\.venv\Scripts\python.exe sort_legacy_participant_recordings.py "D:\Old Recordings" --preview
   .\.venv\Scripts\python.exe sort_legacy_participant_recordings.py "D:\Old Recordings" --preview --show-files
   .\.venv\Scripts\python.exe sort_legacy_participant_recordings.py --person-folder "D:\Old Recordings\Example" --output-root "D:\Old Recordings" --preview
   .\.venv\Scripts\python.exe sort_legacy_participant_recordings.py "D:\Old Recordings" --gap-minutes 240
   ```

3. Know the destination: files land in `Recordings-YYYYMMDD\<username>\<original filename>` under the archive root, or under `--output-root` in one-person mode. Screen and unnamed files stay.
4. Know the grouping: Clips group per exact username using gaps between filename start times. Default cutoff is 360 minutes; `--gap-minutes` changes it. An appearance uses its first Clip's date (so a short overnight gap stays on the earlier date); appearances spanning 24 hours or more are flagged.
5. Know the filename shapes: `<username>_YYMMDD_HHMMSS.mp4` or `<username>_YYYYMMDD_HHMMSS.mp4` (years 2000-2099). Loose Clips use the exact username prefix. Inside a person folder, a named Clip must match that folder's exact spelling; mismatch stays and is reported in both modes.
6. Check the preview: `--preview` is read-only (counts, dates, exclusions, blockers). Without a folder argument it prompts interactively; empty input cancels. `--show-files` adds every planned move and exclusion reason. A partial plan says plainly it is partial, not an all-clear, lists eligible moves and separately lists each held appearance with reason. With no eligible appearance there is no approval prompt and nothing moves.
7. Approve carefully: to move, run without `--preview`, read the preview, stop any recorder or cleanup using the folder, type `MOVE`. Anything else cancels. Approval covers only the eligible moves shown; held appearances and new/changed work need a fresh preview and approval.
8. Know the safety checks: before moving it checks actual destination parents/subdirectories: refuses links/junctions, cross-volume moves, wrong-spelling existing folders, occupied targets, colliding planned folders/filenames, and invalid Windows names. Case variants that would share one destination Person Folder are held before approval even with different filenames. A conflict holds only affected appearances. It saves the approved appearance/day mapping and source identities in hidden `.legacy_sort_approved_moves_*.json` beside the output root before moving, moves only approved eligible Clips serially (newest first per person), stops only affected appearances on late conflicts, and never undoes/duplicates completed moves. After an interruption or partial run, the next preview keeps the original approved day for unfinished Clips, shows only remains, and asks `MOVE` again; new work still needs its own approval.
9. Know the cleanup: after approved moves, emptied legacy Person Folders go to the recycle bin only when they are the exact folder and truly empty. A folder with remaining held/mismatched/other files stays and is reported.
10. Read exit codes: `0` preview/cancel/clean success, `1` blocked/problem/partial/noninteractive refusal, `2` bad input.

## 7. Unattended Windows

Follow these steps to run the Automator and optional planned restarts without a person clicking Start.

### Part A - Set up the visible sign-in task

#### Step 1 - Confirm the launcher works

Test `launch-automator.cmd` by hand first (section 2, step 7). The foreground launcher is ready for a manual start or a Task Scheduler **At log on** task.

#### Step 2 - Create the task under the intended account

1. Open Task Scheduler and create a task under the intended Windows account with these exact field values:

| Field | Value |
|---|---|
| Trigger | **At log on**, for the intended account |
| Action - Program/script | `C:\Windows\System32\cmd.exe` |
| Action - Add arguments | `/d /c ""C:\path with spaces\launch-automator.cmd""` for the default environment; `/d /c ""C:\path with spaces\launch-automator.cmd" "D:\custom env with spaces""` when passing a custom environment folder |
| Action - Start in | `C:\path with spaces` (the full checkout folder) |
| General - Run only when user is logged on | Yes, for that same account |
| Settings - Do not start a new instance | Yes |
| Settings - Stop the task if it runs longer than | No runtime limit |
| Settings - If the task fails, restart on a schedule | No automatic retry |
| Settings - Start the task only if the computer is on AC power | Off; allow start and continuation on battery for unattended operation |

2. Follow the quoting rules for the arguments field: wrap the launcher path in quotes whenever it contains spaces, and wrap an optional environment path in its own quotes. The whole argument text after `/c` is enclosed in one extra pair of outer quotes as shown. Paths without spaces may be written more simply, but consistent quoting is safer. Do not put any token, OBS password or Windows password in the task arguments.

#### Step 3 - Keep the task visible and understand the limits

1. Keep the task **visible/foreground**. The launcher never detaches, uses `pythonw`, waits for a keypress or masks the Automator's exit code.
2. Use the normal account with its existing privileges; do not grant special rights automatically. For an actual planned reboot, Windows' shutdown right (the normal "Shut down the system" privilege) is required; if the account cannot request a restart, the handoff records a definite refusal and resumes ordinary work.
3. Plan for sign-in: the task returns a visible desktop Automator only after the intended account signs in. Unattended return therefore needs an already-arranged Windows auto-login to that account's desktop. Manual sign-in also works. A **locked desktop** can still block clicks, and if nobody signs in there is no visible launch. Do not configure auto-login, collect credentials, or substitute a boot trigger, Windows service or automatic restart sign-on; those are not equivalent to this visible logon task.

#### Step 4 - Know how to stop or disable each part

1. Press Ctrl+C in the visible Automator console for a graceful stop.
2. Disabling the scheduled task stops future sign-in launches only; it does not stop an already-running Automator.
3. Ending the task process does **not** cancel a Windows shutdown request already accepted by Windows.
4. Disabling planned reboot is a separate `.env` switch (`WINDOWS_REBOOT_ENABLED=false`); either can be turned off without the other.

### Part B - Enable planned Windows reboot

#### Step 1 - Know how it behaves

This option is off by default and only the long-running Windows Automator checks it at runtime. It is separate from Schedule Shutdown/Suspend, Recovery, OBS and helper restarts. Settings are read once at startup:

- `WINDOWS_REBOOT_ENABLED` (default `false`; invalid stays off and is reported).
- `WINDOWS_REBOOT_AFTER_DAYS` (default `1`; decimal days `0.5`-`365` inclusive, written with a decimal point; `0.5` means 12 hours). It measures elapsed Windows **boot** uptime in 24-hour days. A real Windows restart resets it; restarting the Automator does not. It is a minimum uptime, not a guaranteed reboot time: after it elapses, wait for the next eligible check inside an applicable Maintenance Window.
- `WINDOWS_REBOOT_WINDOW_START` (default `05:00` local `HH:MM`; fixed 30-minute window, inclusive start/exclusive end, wrapping midnight if needed, e.g. `23:45`-`00:15`). For intervals under one day, a second window opens 12 wall-clock hours later (`17:00` by default); at 12 hours there are two windows, at 24 hours or more only one. Clock times use local wall-clock, so repeated fall-back times cannot permit a second attempt on one boot.
- `WINDOWS_REBOOT_ALLOW_DURING_ALLOWED_PERIOD` (default `false`; overrides only the outside-period condition, never any safe-stop check).
- `WINDOWS_REBOOT_FORCE_HUNG_WORKERS` (default `true` when reboot is enabled; allows the bounded force-close of positively identified hung owned workers after an ordinary stop attempt; `false` requires a clean stop; never forces Windows to close other applications).

#### Step 2 - Decide the conditions and edit `.env`

1. Know that an invalid applicable companion value disarms reboot for that run and reports why; other work continues.
2. Know that unknown boot identity, elapsed uptime, state or Schedule validity prevents submission.
3. Know that a missing `schedule.json` is valid and counts as always allowed, so it needs `WINDOWS_REBOOT_ALLOW_DURING_ALLOWED_PERIOD=true`. Example for a machine with no Schedule file:

   ```env
   WINDOWS_REBOOT_ENABLED=true
   WINDOWS_REBOOT_AFTER_DAYS=1
   WINDOWS_REBOOT_WINDOW_START=05:00
   WINDOWS_REBOOT_ALLOW_DURING_ALLOWED_PERIOD=true
   ```

4. Know that a bad or unreadable current Schedule edit vetoes reboot even while ordinary work keeps its last good copy; fix the Schedule and wait for the next eligible check. Special Dates, Holiday Closures and overnight tails use the same effective Schedule decision.
5. Know the timing: a missed or slept-through window defers to the next window; there is no catch-up, memory threshold or forced make-up. Reboot is never checked or requested by rehearsal, `--check-obs`, standalone helpers, legacy tools or Android. The Automator logs off/armed/held state and due/deferral reasons on changes. If Windows or the Automator is completely frozen and cannot execute the handoff, the software cannot restart it.

#### Step 3 - Understand the handoff before relying on it

Manual and scheduled normal launches share one instance guard before ordinary work, and a machine-wide attempt guard prevents a second reboot submission. Process ownership is proved beyond a bare PID.

| Stage | What happens |
|---|---|
| Before preparation | Requires a visible interactive Windows run and durable accessible per-machine handoff state (`%LOCALAPPDATA%\tg-ui-automation\reboot-handoff` unless overridden for tests). Defers for independent supported writers (cleanup, List Recorder, legacy mover/sorter) that are busy or cannot be accounted for; never forcibly stops them. Supported entry points refuse new conflicting starts during handoff. A deferral before durable preparation does not spend that boot's attempt. |
| `preparing` - ordinary stop | Writes current boot identity and phase atomically before quiescing. Allows up to 90 seconds total for cooperative stop with bounded calls. Blocks new work/launches/reconnects. Confirms both kinds of recording stopped, owned/adopted List Recorder helpers acknowledged safe closure and exited, no matching writer survives, CSV is flushed or confirmed events stay durable for replay without damaging the last complete CSV, owned cleanup finishes any publication/disposition in flight, saves resumable status, acknowledges and exits, owned broadcast stops and OBS closes, and Launch Arrangement restoration is verified when Screen Fix is on. Preserves pending work; reboot never completes a Recording Day or creates a new cleanup offer. |
| `preparing` - forced stop (when enabled) | If an owned worker hangs, allows up to **30 more seconds**. Records interrupted work durably **before** termination, then positively rechecks the process and its owned descendants. Force-closes only a worker with verified ownership and a recoverable interruption boundary (a recorder, its writer, owned OBS, or owned cleanup outside an unproved publication/disposal step). Never terminates a manually started/foreign process by name or PID; an adopted helper that cannot be proved force-eligible must stop cooperatively. Verifies actual exit and no surviving owned writer. An open Clip may be incomplete: preserve it for normal recovery, never claim a clean close or fabricate a CSV event; previously confirmed CSV events stay durable and the last complete CSV stays. Cleanup Originals, pending status and prior results stay. If safety cannot be proved, the force budget expires, state cannot be saved, an unsafe/unknown writer remains, or screen restoration cannot be verified, no reboot is requested. Forced exits and work needing recovery are logged. |
| `submitting` | Rechecks clock/window, effective Schedule validity/permission, process ownership, and verified clean or forced-with-durable-recovery stop immediately before the OS call. Ctrl+C before submission cancels reboot and performs normal stop. Writes `submitting` durably before calling Windows; failure to write means no call. Uses exactly `shutdown.exe /r /t 0` with no `/f`, `/g`, elevation attempt or positive timer. At most one request per boot identity. |
| Definite no request | Failed preparation, expired/changed window or Schedule, launch failure, or proven OS refusal records a failed/canceled phase and reason, then resumes normal work from observed state, reusing surviving owned children and replacing only proved exits. A same-boot stale `preparing` record proves no submission and is reconciled similarly. The boot's attempt stays spent after durable preparation. If preparation cannot be recorded initially, reboot is disabled for the run and ordinary work continues. |
| Accepted or uncertain | Exit code 0 acknowledges a request, not a completed restart. A 10-second command timeout, lost/ambiguous result, or same-boot `submitting`/accepted record may still reboot Windows. Keep affected starts held, including on a fresh Automator start even with reboot now off. At 120 seconds from submission with no new boot, log `reboot unconfirmed` and stay visibly held without reissue. Corrupt or inaccessible state that could hide a request also holds affected starts until reconciled. Check Windows for a blocked restart, save other work, and complete a controlled Windows restart; do not delete the handoff state or assume ending the task cancels Windows shutdown. |
| New boot | Confirming a genuinely different Windows **boot identity** (not PID/process restart or a clock reading) records the boot change, clears the prior hold, and resumes normal startup from the current Schedule, existing claims/CSV and pending cleanup state. No helper restarts the Automator; visible startup still waits for the account's sign-in. |

### Part C - Troubleshooting

Use this checklist when something does not work:

1. **Clicks do nothing:** check for elevated Telegram vs non-elevated Automator, a locked screen, or a minimized/disconnected Remote Desktop session; check whether the Click Target is covered or outside the 800x600 window. Under `quiet`, `Windows would not switch focus; carrying on.` cannot appear; under `force` it is a harmless note.
2. **Screen keeps changing or "Size tool refused: Couldn't find a matching Display Mode":** check `SCREEN_RESOLUTION` and `SCREEN_ROTATION`; the tool only controls the Windows main display and only chooses a mode its own list offers. Turn `SCREEN_FIX_ENABLED` off to abandon enforcement and restoration.
3. **OBS stays silent / check fails:** confirm OBS's WebSocket server and password, the host/port, both programs at the same privilege level, and the OBS program path. `--check-obs` reports which line failed without going live. A refused stream start is retried; read OBS's own log for the site's reason. The OBS client's own log lines must stay silenced (they would print the password); if you see the password in the Automator log, stop and fix that first.
4. **Recording stops on its own:** free space below the stop level, missing `ffmpeg`, or a bad/empty stream URL/address. The Automator logs the last lines from a recorder that died on its own; normal stop never dumps those lines. A missing Telegram file does no window work and resumes by itself when the file returns; screen fix, broadcast, recording and List Recorder carry on.
5. **A policy-enabled List Recorder records nobody:** read its log for the setting name or age reason. Cold start, invalid policy settings, a missing/invalid local file, expiry at max age, or an unreachable GitHub source with no valid recent confirmation holds all new starts. Fix the policy or `.env`, then restart the List Recorder for startup-only settings; valid live file edits apply without restart. Existing running children are not stopped by expiry alone; a newly accepted exclusion still closes one.
6. **Cleanup finished code 1 or 0?** Code `0` means the day is complete (including Settled Days without output); `1` means unfinished/not ready with a reason in the summary and `cleanup-day.txt`; `2` means bad input. A hold waits and leaves Originals; fix disk/tool/gate or run by hand again. A day with pending or protected Originals may still have a valid top-level day file; read the group and pending lines.
7. **Reboot did not happen or stays held:** check the log for off/armed/held and the safe reason. Common causes are inside an Allowed Period without opt-in, an invalid current Schedule, uptime below the minimum, outside the 30-minute window, an independent writer busy, failed stop or screen restore, or an accepted/uncertain request held for 120 seconds. Do not delete handoff state to force starts while a restart may still be pending; check Windows and complete a controlled restart.
8. **A test run of the task only opens a command window in the working folder:** the library folder ("Start in") is only where the task starts; it does not choose what to run. Recheck the Action fields:
   - Program/script must be `C:\Windows\System32\cmd.exe`.
   - Add arguments must not be empty. Replace the example path with the real full path to `launch-automator.cmd` on that computer: `/d /c ""C:\real\checkout\launch-automator.cmd""` (add `"D:\real custom env"` before the final quote for a custom environment).
   - Start in is the real full checkout folder, not the launcher file.
   - Test the same action by hand from another folder in Command Prompt: `"C:\Windows\System32\cmd.exe" /d /c ""C:\real\checkout\launch-automator.cmd""`.
   - Then check `%LOCALAPPDATA%\tg-ui-automation\launcher-startup.log` in the account the task runs as. No file means the task never reached the launcher (usually an empty/wrong argument or wrong path). A file ending in `error:` names the launcher problem. A file with `starting main.py` and an exit code shows the Automator itself started and ended.
   - If the log is missing but the task runs under another account, look in that account's local app data instead.

## 8. Settings and upgrade reference

All settings are read from `.env` (process environment values override `.env`) unless noted. "Startup" means read once when that program starts; "live" means re-read on refresh. Missing lines use defaults silently; except `FOLDER_PREFIX` (empty means no prefix), blank or invalid values warn once (naming the setting where provided) and fall back to the default shown.

### Desktop and window settings (Automator startup)

| Setting | Type / accepted values | Default | Example | Invalid behavior |
|---|---|---|---|---|
| `TELEGRAM_PATH` | Program file path | `%APPDATA%\Telegram Desktop\Telegram.exe` | `TELEGRAM_PATH=C:\Apps\Telegram.exe` | Empty warns and uses default; missing named file logs once and refuses all Telegram/window work until it returns (screen fix, broadcast, recording, List Recorder continue). |
| `PRIMARY_WINDOW_TITLE` | Exact window title text | `Telegram` | `PRIMARY_WINDOW_TITLE=Telegram` | Blank warns and uses default. Title match is exact. |
| `SECOND_WINDOW_TITLE` | Exact window title text | `secondWindowTitle` | `SECOND_WINDOW_TITLE=Live Control` | Used as written; no validation. |
| `SCREEN_RESOLUTION` | `WxH` positive width and height | `1920x1080` | `SCREEN_RESOLUTION=1600x900` | Invalid warns and uses default. |
| `SCREEN_ROTATION` | `0`, `90`, `180`, `270` degrees | `0` | `SCREEN_ROTATION=90` | Non-integer warns/falls back; other integers clamp to 0. |
| `SCREEN_FIX_ENABLED` | On/off word: `true/false`, `1/0`, `yes/no`, `on/off`, any case | `true` | `SCREEN_FIX_ENABLED=true` | Unknown warns and uses default `true`. |
| `CLICK_POINTS` | Semicolon-separated `x,y` pairs in 100%-scale pixels | `44,240;207,119;755,113` | `CLICK_POINTS=44,240;207,119;755,113` | Empty/malformed warns and uses default. |
| `SECOND_WINDOW_SIZE` | `WxH` or `maximized` | `1280x1032` | `SECOND_WINDOW_SIZE=maximized` | Invalid warns and uses default; clamped live to screen. |
| `SECOND_WINDOW_POS` | `x,y` | `0,0` | `SECOND_WINDOW_POS=100,50` | Invalid warns and uses default. |
| `KILL_COOLDOWN_SECONDS` | Positive whole seconds | `60` | `KILL_COOLDOWN_SECONDS=120` | Invalid/non-positive warns and uses default. |
| `SECOND_WINDOW_RETRY_LIMIT` | Positive whole count | `3` | `SECOND_WINDOW_RETRY_LIMIT=5` | Invalid/non-positive warns and uses default. |
| `CLICK_RETRY_INTERVAL` | Positive seconds (fractions allowed) | `3.0` | `CLICK_RETRY_INTERVAL=2.5` | Invalid/non-positive warns and uses default. |
| `CLICK_DELAY_SECONDS` | Finite seconds > 0 (fractions allowed) | `0.5` | `CLICK_DELAY_SECONDS=1.0` | Zero, negative, non-finite or text warns once and uses default. |
| `WINDOW_RAISE_MODE` | `quiet` or `force` (trimmed, case-insensitive) | `quiet` | `WINDOW_RAISE_MODE=force` | Unknown warns and uses default. |
| `LOG_LEVEL` | `DEBUG`, `INFO`, `WARNING`, `ERROR` (case-insensitive) | `INFO` | `LOG_LEVEL=DEBUG` | Unknown warns and uses `INFO`. Shared by the Automator, List Recorder and Daily Cleanup. |

### Shared folder settings (startup, all three programs)

| Setting | Type / accepted values | Default | Example | Invalid behavior |
|---|---|---|---|---|
| `RECORDINGS_DIR` | Absolute Windows path (drive or UNC) | `Recordings` next to the program | `RECORDINGS_DIR=D:\Recordings` | Relative/empty warns and uses default; created when needed. |
| `FOLDER_PREFIX` | Text; empty allowed | empty (date-only folder) | `FOLDER_PREFIX=Clips` | Trimmed; empty means no prefix with no warning. Read once at startup. |

### Broadcast settings (Automator startup)

| Setting | Type / accepted values | Default | Example | Invalid behavior |
|---|---|---|---|---|
| `BROADCAST_ENABLED` | On/off word | `false` | `BROADCAST_ENABLED=true` | Unknown warns and stays off. Only broadcast switch; off also stops existing stream/OBS once and disables screen recording. |
| `BROADCAST_OBS_HOST` | Host name/IP text | `127.0.0.1` | `BROADCAST_OBS_HOST=127.0.0.1` | Empty warns and uses default. |
| `BROADCAST_OBS_PORT` | Whole number 1–65535 | `4455` | `BROADCAST_OBS_PORT=4455` | Out of range/text warns and uses default. |
| `BROADCAST_OBS_PASSWORD` | Text secret; trimmed, never logged | empty | `BROADCAST_OBS_PASSWORD=your-placeholder` | Empty accepted; OBS refuses connection and logs why once. Never commit real value. |
| `BROADCAST_OBS_PATH` | Program file path | `C:\Program Files\obs-studio\bin\64bit\obs64.exe` | `BROADCAST_OBS_PATH=D:\OBS\obs64.exe` | Empty warns and uses default; missing file logs once and broadcasting off for the run. |

### Screen recording settings (Automator startup)

| Setting | Type / accepted values | Default | Example | Invalid behavior |
|---|---|---|---|---|
| `RECORD_MODE` | `off`, `long-living`, `follow-schedule` (trimmed, case-insensitive) | `off` | `RECORD_MODE=follow-schedule` | Unknown warns and uses `off`. Also requires Broadcast Switch on and stream URL. |
| `RECORD_STREAM_URL` | Stream address text | empty | `RECORD_STREAM_URL=http://127.0.0.1:8000/live.m3u8` | Empty means recording cannot start (logged when recording is wanted). |
| `RECORD_LIST_ENABLED` | On/off word | `false` | `RECORD_LIST_ENABLED=true` | Unknown warns and stays off. Controls Automator supervision of List Recorder. |
| `RECORD_CLIP_SECONDS` | Positive whole seconds | `7200` | `RECORD_CLIP_SECONDS=3600` | Invalid/non-positive warns and uses default. |
| `RECORD_RECONNECT_SECONDS` | Positive seconds | `5` | `RECORD_RECONNECT_SECONDS=10` | Invalid/non-positive warns and uses default. |
| `RECORD_FFMPEG_PATH` | Program name/path | `ffmpeg` | `RECORD_FFMPEG_PATH=C:\ffmpeg\bin\ffmpeg.exe` | Empty warns and uses default. |
| `RECORD_DISK_WARN_GB` | Positive gigabytes | `10` | `RECORD_DISK_WARN_GB=20` | Invalid/non-positive warns and uses default. |
| `RECORD_DISK_STOP_GB` | Positive gigabytes, must be below warn | `2` | `RECORD_DISK_STOP_GB=1` | Invalid/non-positive warns and uses default; stop >= warn resets both to 10 and 2. |
| `IGNORE_DISK_CONSTRAINTS` | On/off word | `false` | `IGNORE_DISK_CONSTRAINTS=false` | Unknown warns and uses `false`. True bypasses all free-space guards (unsafe if disk fills). |
| `CLEANUP_TIME` | Local clock `HH:MM` (00:00–23:59) | `04:00` | `CLEANUP_TIME=05:30` | Invalid warns and uses `04:00`. Used by automatic cleanup under Long-living or no Schedule. |

### List Recorder settings (List Recorder startup)

| Setting | Type / accepted values | Default | Example | Invalid behavior |
|---|---|---|---|---|
| `STREAMS_URL` | List address text | `http://127.0.0.1:8479/` | `STREAMS_URL=http://127.0.0.1:9000/` | Empty warns and uses default. |
| `STREAMS_POLL_SECONDS` | Positive seconds | `5` | `STREAMS_POLL_SECONDS=3` | Invalid/non-positive warns and uses default. |
| `STREAMS_CLIP_SECONDS` | Positive whole seconds | `900` | `STREAMS_CLIP_SECONDS=1200` | Invalid/non-positive warns and uses default. |
| `STREAMS_RECONNECT_SECONDS` | Positive seconds | `5` | `STREAMS_RECONNECT_SECONDS=5` | Invalid/non-positive warns and uses default. |
| `STREAMS_RETRY_LIMIT` | Positive whole count | `2` | `STREAMS_RETRY_LIMIT=3` | Invalid/non-positive warns and uses default. |
| `STREAMS_RETRY_RESET_SECONDS` | Positive seconds | `120` | `STREAMS_RETRY_RESET_SECONDS=300` | Invalid/non-positive warns and uses default. |
| `STREAMS_FFMPEG_PATH` | Program name/path | `ffmpeg` | `STREAMS_FFMPEG_PATH=ffmpeg` | Empty warns and uses default; missing program stops List Recorder (exit 1). |
| `STREAMS_DISK_WARN_GB` | Positive gigabytes | `10` | `STREAMS_DISK_WARN_GB=20` | Invalid/non-positive warns and uses default. |
| `STREAMS_DISK_STOP_GB` | Positive gigabytes, below warn | `2` | `STREAMS_DISK_STOP_GB=1` | Invalid warns/default; stop >= warn resets both to 10 and 2. |
| `STREAMS_UNTRUNC_PATH` | Program name/path; empty means bundled | `tools\untrunc\untrunc.exe` beside programs | `STREAMS_UNTRUNC_PATH=untrunc.exe` | Empty/absent means bundled, never "off"; missing/failed tool reported by check and cleanup holds. No setting can disable repair. |

### Live policy settings (List Recorder startup; unused settings ignored in off mode)

| Setting | Type / accepted values | Default | Example | Invalid behavior |
|---|---|---|---|---|
| `STREAMS_POLICY_SOURCE` | `off`, `local`, `github` (trimmed) | `off` | `STREAMS_POLICY_SOURCE=local` | Explicit blank/unknown invalid; holds all new List starts and names setting. Off reads no policy/cache. |
| `STREAMS_POLICY_LOCAL_PATH` | Absolute file path outside repo; file not folder | unset | `STREAMS_POLICY_LOCAL_PATH=C:\Automation\policy.json` | Required in local mode; missing/relative/folder/in-repo invalid → hold new starts. |
| `STREAMS_POLICY_GITHUB_OWNER` | One path component, no spaces/slashes | unset | `STREAMS_POLICY_GITHUB_OWNER=your-owner` | Required in GitHub mode; invalid → hold new starts. |
| `STREAMS_POLICY_GITHUB_REPO` | One path component | unset | `STREAMS_POLICY_GITHUB_REPO=your-private-repo` | Required in GitHub mode; invalid → hold new starts. |
| `STREAMS_POLICY_GITHUB_PATH` | Repo-relative path with `/`, no empty/`.`/`..` components | unset | `STREAMS_POLICY_GITHUB_PATH=policy/recording-policy.json` | Required in GitHub mode; invalid → hold new starts. |
| `STREAMS_POLICY_GITHUB_REF` | Nonempty branch or commit ref | unset | `STREAMS_POLICY_GITHUB_REF=main` | Required in GitHub mode; invalid → hold new starts. |
| `STREAMS_POLICY_GITHUB_TOKEN` | One token with no whitespace/control characters; secret | unset | `STREAMS_POLICY_GITHUB_TOKEN=github_pat_REPLACE_ME` | Required in GitHub mode; invalid → hold new starts. Never log/commit/put in URL. |
| `STREAMS_POLICY_GITHUB_API_VERSION` | ISO date, year ≥ 2000 | `2026-03-10` | `STREAMS_POLICY_GITHUB_API_VERSION=2026-03-10` | Invalid → hold new starts. |
| `STREAMS_POLICY_CACHE_PATH` | Absolute file path outside repo, not folder | `%LOCALAPPDATA%\tg-ui-automation\stream-policy-cache.json` | `STREAMS_POLICY_CACHE_PATH=C:\Users\You\AppData\Local\tg-ui-automation\stream-policy-cache.json` | Invalid/empty → hold new starts (GitHub mode only). |
| `STREAMS_POLICY_REFRESH_SECONDS` | Finite number ≥ 1 second | `30` | `STREAMS_POLICY_REFRESH_SECONDS=15` | Invalid → hold new starts. |
| `STREAMS_POLICY_TIMEOUT_SECONDS` | Finite number ≥ 1 and ≤ refresh interval | `5` | `STREAMS_POLICY_TIMEOUT_SECONDS=3` | Invalid → hold new starts. |
| `STREAMS_POLICY_MAX_AGE_SECONDS` | Finite number ≥ refresh + timeout | `900` | `STREAMS_POLICY_MAX_AGE_SECONDS=600` | Invalid → hold new starts. |
| `STREAMS_POLICY_MAX_BYTES` | Whole number 1–1048576 bytes | `65536` | `STREAMS_POLICY_MAX_BYTES=32768` | Invalid → hold new starts; checked on actual bytes before parsing. |

### Daily Cleanup settings (entry startup; read by hand run and by the engine)

| Setting | Type / accepted values | Default | Example | Invalid behavior |
|---|---|---|---|---|
| `LONGEST_SIDE` | Positive even pixel count | `1280` | `LONGEST_SIDE=1920` | Invalid/non-even warns and uses default. |
| `SHORTEST_SIDE` | Positive even pixel count | `720` | `SHORTEST_SIDE=1080` | Invalid/non-even warns and uses default; if larger than longest, swapped with warning. |
| `VIDEO_BITRATE` | Positive number with optional `k`, `M`, `G` suffix | encoder's own target | `VIDEO_BITRATE=1500k` | Invalid warns and uses encoder default. |
| `VIDEO_MAXRATE` | Positive number with optional `k`, `M`, `G` suffix | `1000k` | `VIDEO_MAXRATE=4M` | Invalid warns and uses `1000k`; if target above ceiling, ceiling raised with warning. |
| `CLEANUP_EMPTY_CLIPS` | `drop` or `keep` | `drop` | `CLEANUP_EMPTY_CLIPS=keep` | Unknown warns and uses `drop`. |
| `CLEANUP_PICTURELESS_DAY_FILE` | `black` or `sound-only` | `black` | `CLEANUP_PICTURELESS_DAY_FILE=sound-only` | Unknown warns and uses `black`. Retained for the Android bundle contract; Windows picture-first cleanup omits proved pictureless Clips and records Settled Day without output instead of building black/sound-only result. |
| `CLEANUP_THIN_DAYS` | `keep-going` or `refuse-thin` | `keep-going` | `CLEANUP_THIN_DAYS=refuse-thin` | Unknown warns and uses `keep-going`. |
| `CLEANUP_STRAY_DAY_FILE` | `adopt` or `park-and-rebuild` | `adopt` | `CLEANUP_STRAY_DAY_FILE=park-and-rebuild` | Unknown warns and uses `adopt`. |
| `CLEANUP_LEFTOVER_ORIGINALS` | `finish` or `report-only` | `finish` | `CLEANUP_LEFTOVER_ORIGINALS=report-only` | Unknown warns and uses `finish`. |
| `CLEANUP_GATE` | `count`, `schedule`, `off` | `count` | `CLEANUP_GATE=schedule` | Unknown/blank warns and uses `count`. |
| `CLEANUP_GATE_COUNT` | Whole number ≥ 0; 0 means never | `2` (provisional) | `CLEANUP_GATE_COUNT=1` | Negative/text warns and uses `2`. |
| `CLEANUP_GATE_SETTLE_SECONDS` | Whole number ≥ 0 seconds; 0 immediate | `30` | `CLEANUP_GATE_SETTLE_SECONDS=60` | Negative/text warns and uses `30`. |
| `CLEANUP_GATE_POLL_SECONDS` | Positive whole seconds ≥ 1 | `30` | `CLEANUP_GATE_POLL_SECONDS=10` | Invalid/non-positive warns and uses `30`. |

### Planned reboot settings (Automator startup; only long-running Windows Automator acts)

| Setting | Type / accepted values | Default | Example | Invalid behavior |
|---|---|---|---|---|
| `WINDOWS_REBOOT_ENABLED` | On/off word | `false` | `WINDOWS_REBOOT_ENABLED=true` | Unknown reports why and stays off. Enabling starts checking; companions validated. |
| `WINDOWS_REBOOT_AFTER_DAYS` | Decimal days `0.5`–`365` with decimal point (0.5 = 12 h) | `1` | `WINDOWS_REBOOT_AFTER_DAYS=0.5` | Invalid when enabled reports and disarms reboot for the run; when disabled ignored. |
| `WINDOWS_REBOOT_WINDOW_START` | Local `HH:MM` 00:00–23:59; 30-minute window | `05:00` | `WINDOWS_REBOOT_WINDOW_START=23:45` | Invalid when enabled reports and disarms reboot for the run; when disabled ignored. |
| `WINDOWS_REBOOT_ALLOW_DURING_ALLOWED_PERIOD` | On/off word | `false` | `WINDOWS_REBOOT_ALLOW_DURING_ALLOWED_PERIOD=true` | Invalid when enabled reports and disarms reboot for the run; never bypasses safe-stop checks. |
| `WINDOWS_REBOOT_FORCE_HUNG_WORKERS` | On/off word | `true` (when enabled) | `WINDOWS_REBOOT_FORCE_HUNG_WORKERS=false` | Invalid when enabled reports and disarms reboot for the run; false requires clean stop. |

### File locations, commands and status codes

| Item | Location / value |
|---|---|
| Settings | `.env` in checkout root; template `example.env`; process environment overrides `.env`. Never commit `.env`. |
| Schedule | `schedule.json` next to programs; example `example.schedule.json`. Missing means always allowed. |
| Day Folders | Under `RECORDINGS_DIR`: `<FOLDER_PREFIX>-<YYYYMMDD>` or `<YYYYMMDD>`. |
| Person Folders | Inside Day Folder, named by Clean Name. Claims in hidden `.list_recorder_claims` beside Day Folders. |
| Identity journal | `<Day Folder>\recording-identity.csv` (List Recording only). |
| Cleanup note | `<Day Folder>\cleanup-day.txt`; optional operator file `cleanup-recovery.json`. |
| Logs | `telegram_monitor.log`, `record_streams.log`, `cleanup.log` beside programs; move/sort report files in their folders. |
| Handoff state | `%LOCALAPPDATA%\tg-ui-automation\reboot-handoff` (test override `TGUI_HANDOFF_STATE_DIR`). |
| Launcher diagnostic | `%LOCALAPPDATA%\tg-ui-automation\launcher-startup.log`. |
| Policy cache default | `%LOCALAPPDATA%\tg-ui-automation\stream-policy-cache.json` (GitHub mode only). |

Commands and exit codes:

| Command | Mode | Exit codes |
|---|---|---|
| `python main.py` | Normal long-running Automator | `0` after Ctrl+C or normal exit; `1` duplicate instance or fatal startup refusal. |
| `python main.py --dry-run` | Rehearsal (desktop work) | Normal completion; refused/missing prerequisites produce log/stop behavior. |
| `python main.py --check-obs` | Read-only broadcast check | `0` OBS answered; `1` OBS did not answer; broken Schedule refuses startup. |
| `launch-automator.cmd [abs-venv]` | Foreground launch | Forwards Automator status; `2` bad argument/missing/unusable interpreter/cwd failure. |
| `python record_streams.py` | Manual List Recorder | `0` after Ctrl+C/automator stop closing Clips; `1` missing recorder program or handoff refusal. |
| `python daily_cleanup.py [--check-cleanup] [--encoder NAME] [DayFolder]` | Cleanup run/check | `0` complete/ready; `1` unfinished/not ready; `2` bad input/argument/unknown encoder. |
| `python move_old_recordings.py [SAVE FOLDER]` | One-off mover (`--help` read-only) | `0` done/help; `1` refused/held conflict; `2` bad input. |
| `python sort_legacy_participant_recordings.py ... [--preview]` | Legacy sorter (`--preview` read-only) | `0` preview/cancel/success; `1` blocked/problem/partial/noninteractive refusal; `2` bad input. |

### Plain output and diagnostics

On Windows the five supported commands (Automator including rehearsal and OBS check, List Recorder, Daily Cleanup run/check, old-recordings mover, legacy participant sorter) use Colorama to accent only severity/status labels: green for ready/success, yellow for warning/hold, red for error/refusal, reset immediately. Ordinary progress, debug, help, prompts, launcher preflight and sorter approval prompts stay plain. Color is decided separately for stdout and stderr on each actual interactive console; redirected, missing or unsupported streams are plain. A nonempty process `NO_COLOR` setting disables color on both streams. Escape codes are never written into logs, day notes, saved reports, CSV, machine-readable output or discarded helper streams. Color never changes wording, routing, approval behavior or exit codes. Android Termux has no Colorama dependency or color behavior. The historical `ffmpeg_cmd.ps1` PS script remains a manual backup only and is unsupported; neither it nor personal storyboard scripts were changed.

### Tests and which checks touch what

Run the assembled suite from the checkout with the project interpreter:

```powershell
.\.venv\Scripts\pytest -q
```

or `.\.venv\Scripts\python.exe -m pytest -q`.

- **Read-only checks:** `main.py --check-obs` does not open OBS, start/stop streams, change windows/screen, or write files except its normal log; `move_old_recordings.py --help` prints usage only; sorter `--preview` reads names/metadata and writes no archive changes (it may report/read saved approval state); `daily_cleanup.py --check-cleanup` without a folder runs readiness probes (including a tiny encode/tool probe) and never touches Clips; with a Day Folder it also creates then removes one tiny write-probe file there.
- **Desktop work:** a normal `main.py` run and `--dry-run` really move/resize windows, click, and (when Screen Fix is on) change the screen during the run and restore it on exit. Do not run them on a machine someone is using unless intended.
- **Disposable test files:** the automated test suite uses temporary folders, generated or synthetic media, substitute recyclers and fake network/Windows restart requests. It does not install a scheduled task, call a real Windows restart, use live credentials, or modify real recordings. Use a disposable checkout/location when running tests; `pytest` creates temporary files and local fake process launches, and some media checks look for `ffmpeg`/`ffprobe` on PATH. Tests do not prove real sign-in/task behavior, a real permitted restart, a real GitHub/local policy deployment, or the historical December media.

### Upgrade and migration notes

- Copy `example.env` beside your old file and compare keys. Add only settings for features you adopt (for example `STREAMS_POLICY_*` and `WINDOWS_REBOOT_*`). All pre-existing keys keep their names and defaults; no key was renamed or removed. Do not replace a working `.env`, and never recreate or commit a private one.
- Keep `.env` values, quoting, secrets, overrides and precedence unchanged when shortening comments. Startup-only settings need the affected program restarted; live policy document edits and `schedule.json` edits apply without restarting the relevant running program (policy file edits live, Schedule edits next cycle).
- If you change `STREAMS_POLICY_SOURCE` or its mode-specific paths/token, restart the List Recorder; live policy content edits within the chosen source apply on refresh. If you switch source modes there is no automatic fallback; select the new source explicitly.
- Upgrade of existing Day Folders does not adopt unclaimed old Person Folders, backfill media/CSV, rewrite old archives, or run historical recovery automatically. Run `daily_cleanup.py --check-cleanup` and clean old days by hand after fixing any reported holds.
- Android cleanup stays separate (no `.env`, no Colorama, no Windows tools, no task/reboot state); historical PowerShell FFmpeg backup and personal storyboard scripts remain outside the supported Windows operator suite.
