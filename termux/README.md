# Daily Cleanup on Android Termux

This is a separate setup for Android Termux. It runs only manual Daily Cleanup on one finished Day Folder. It does not use the Windows setup, `requirements.txt`, `.env`, scheduling, OBS, screen tools, recording, or the Windows index-rebuild binaries. The Windows instructions stay in the main project README.

Termux must report the native Android platform. Generic Linux, WSL, and emulated Linux userlands are not supported by this release.

## 1. Install the Termux packages

Use the Termux main repository and Python's own package manager. No third-party Python package is needed for this cleanup.

```sh
pkg update
pkg install python ffmpeg
python --version
ffmpeg -version
ffprobe -version
```

FFmpeg and FFprobe must come from one matching installation. If FFprobe is missing, readiness will name the missing tool and no cleanup work starts.

## 2. Install the cleanup files

Copy the project checkout to the phone, then run the installer from that checkout. It copies only the files named in its allowlist into `$HOME/tg-ui-automation`; it never downloads or installs anything.

```sh
sh termux/install.sh
```

or:

```sh
python termux/bundle.py install "$HOME/tg-ui-automation"
```

The installed folder contains only the manual cleanup entry, the shared cleanup engine and its portable dependencies, this guide, and the two synthetic repair fixtures needed by the optional index-rebuild check. Do not copy or install the Windows `requirements.txt`, Windows `.env`, Windows tools, logs, recordings, or unrelated commands.

## 3. Create private staging and copy in a finished day

Termux's home folder is app-private. Shared storage links under `~/storage` (for example `~/storage/shared`) are **not** private just because they appear below home. Do not run cleanup on shared storage, removable storage, a live recording tree, or an in-progress transfer.

Create one dedicated private staging folder with private permissions:

```sh
mkdir -m 700 -p "$HOME/tg-ui-automation-staging"
```

Wait until recording has stopped. Copy one finished Day Folder into private staging, for example:

```sh
cp -a "$HOME/storage/shared/Recordings-20260105" "$HOME/tg-ui-automation-staging/Recordings-20260105"
```

Keep a separate source copy. The cleanup must receive an existing Day Folder below the staging root on the same filesystem. It refuses the staging root itself, the reserved recovery folder, links, and anything outside private staging. Use a quoted path when a folder name contains spaces or non-Latin characters.

**Keep username spelling exact.** Cleanup reads each Person Folder, Clip, note path and receipt path letter for letter: `Alice` and `alice` are different people. Copy with `cp -a` so case is preserved. When the day contains two names that differ only in letter case, private staging that can hold both as separate entries lets both finish independently with separate notes and receipts. If two differently cased names resolve to the same physical entry, or a name cannot be checked safely, cleanup refuses that ambiguous part and leaves the files untouched. The same exact-path rule applies to the actual destination you choose for any copy or restore; a destination that folds letter case may already occupy a name, so check it before copying.

## 4. Check and run

The help works without settings or media tools installed:

```sh
python "$HOME/tg-ui-automation/daily_cleanup.py" --help
```

Ask whether this machine is ready without changing any day:

```sh
python "$HOME/tg-ui-automation/daily_cleanup.py" --check
```

Check the staged folder's own storage operations too:

```sh
python "$HOME/tg-ui-automation/daily_cleanup.py" --check "$HOME/tg-ui-automation-staging/Recordings-20260105"
```

Then clean that one finished day:

```sh
python "$HOME/tg-ui-automation/daily_cleanup.py" "$HOME/tg-ui-automation-staging/Recordings-20260105"
```

`--check-cleanup` is the same readiness switch as `--check`. Readiness is console-only: it writes no persistent log, opens no recording or day note, and never moves an Original.

## 5. Optional private settings

Read one optional private JSON file at `~/.config/tg-ui-automation/cleanup.json`. If the file is absent, every default applies. The cleanup does not search for `.env` and does not overlay environment variables. Unknown keys and malformed values are bad input.

Create the folder and file privately, for example to keep Originals:

```sh
mkdir -m 700 -p "$HOME/.config/tg-ui-automation"
printf '{ "CLEANUP_ORIGINALS": "keep" }\n' > "$HOME/.config/tg-ui-automation/cleanup.json"
chmod 600 "$HOME/.config/tg-ui-automation/cleanup.json"
```

Common keys and defaults:

| Key | Default | Meaning |
|---|---|---|
| `LOG_LEVEL` | `INFO` | Diagnostic level; required outcome lines stay visible. |
| `STREAMS_FFMPEG_PATH` | `ffmpeg` | FFmpeg program; FFprobe is bound beside it. A bare name uses the normal search path. |
| `STREAMS_DISK_WARN_GB`, `STREAMS_DISK_STOP_GB` | `10`, `2` | Free-space warning and stop levels in GiB. |
| `CLEANUP_STAGING_ROOT` | `~/tg-ui-automation-staging` | Dedicated private staging root. |
| `CLEANUP_ORIGINALS` | `move-to-recovery` | Default recovery move, or `keep` to leave Originals in place. |
| `STREAMS_UNTRUNC_PATH` | unset | Optional absolute path to a native index-rebuild program; unset means index rebuild is disabled. |
| `CLEANUP_EMPTY_CLIPS` | `drop` | What happens to a Clip that never recorded anything. |
| `CLEANUP_THIN_DAYS` | `keep-going` | Whether a partly salvageable day is built. |
| `CLEANUP_PICTURELESS_DAY_FILE` | `black` | Black picture or sound-only output for a day with no picture. |
| `CLEANUP_STRAY_DAY_FILE` | `adopt` | Prove an unrecorded day file, or park it and rebuild. |
| `CLEANUP_LEFTOVER_ORIGINALS` | `finish` | Finish proved receipt-backed leftover moves, or report only. |

Windows-only gate and recorder keys are rejected.

## 6. Readiness meanings and exit codes

| Exit code | Readiness | Real cleanup |
|---|---|---|
| `0` | Ready within the checked scope. | Day complete, including an already complete day. |
| `1` | Not ready, or the folder is busy with another cleanup. | Machine fault, refusal, cancellation, or unfinished day. |
| `2` | Bad argument, malformed settings, or missing/invalid folder. | Bad argument, malformed settings, or invalid Day Folder. |

Read the lines above the final sentence:

- `Folder storage: not checked` means no folder was supplied to readiness. Supply the staged Day Folder to prove its storage operations.
- `Folder storage: ready` names the checked folder. It does not promise that a particular day fits on disk or will heal.
- `Media tools: not ready` names the missing or unusable FFmpeg/FFprobe pair.
- `Index rebuild: disabled` is a limited-capability notice, not a failed required tool. Local cut and sound rescue still try. Set an absolute native program path only when you have a working tool; a broken requested tool makes readiness fail.
- `busy` means another cleanup holds this Day Folder's lock. Wait for it to finish; a leftover lock name is never permission to force a run.
- `Ready to clean` and `Not ready to clean` are the two readiness endings.

## 7. Default recovery, keep mode, and where files live

Before publication, the finished day file is verified and moved without replacement to the top of the Day Folder. Only then are Originals moved. The default is `CLEANUP_ORIGINALS=move-to-recovery`.

- Verified Day File: at the top of the Day Folder, named like `<Name>_<YYYYMMDD>_<HHMMSS>.mp4`.
- Day note: `cleanup-day.txt` at the top of the Day Folder.
- Retained Originals in the default mode: under `<staging-root>/.cleanup-recovery/<token>/`, keeping each Original's relative path such as `Alice/Alice_20260105_010203.mp4`.
- Receipt: `receipt.json` inside that same `<token>` folder. It records the verified output and each Original by exact path, physical identity, content hash and recovery destination.
- Empty Person Folders moved after success: under `empty-folders` inside the same recovery area.
- Private run logs: `~/.local/state/tg-ui-automation/cleanup/logs/cleanup-*.log`, outside both the Day Folder and the installation.

Moving Originals to private recovery does not free disk space; the bytes still exist. Nothing automatically expires or hard-deletes recovery files. Termux does not use the Android Gallery trash or the Windows recycle bin.

With `CLEANUP_ORIGINALS=keep`, the verified day can still complete, but every Original and Person Folder stays where it is on purpose, and the report says so. This choice is prospective: it does not undo Originals already moved by an earlier run.

**Exact paths in imported notes and receipts.** An imported note or receipt counts only at its exact stored path. A case-only external rename is a discrepancy even when the old spelling still opens: cleanup preserves the files and the receipt, reports the discrepancy, and never rewrites their paths, adopts, rolls back or disposes of them automatically. A unique different-case match may explain what happened, but it is not proof and never authorizes recovery. A corrected import is accepted only when the note and receipt were explicitly corrected to exact paths and the saved object's physical identity and content still match the recorded result; without that proof the files and receipt stay as they are. Genuine duplicate done marks and competing claims for one exact path or physical object still block only the affected recovery.

## 8. Retry an unfinished day safely

Keep the Day Folder and its `cleanup-day.txt` together. Resolve the reported fault, such as missing media tools, low space, or a busy folder, then run the same command again on the same folder.

Do not delete the day note. Do not remove the verified day file. Rename Originals to force a retry is not needed and must not be done. A second run recognises completed work, preserves successful earlier moves, and only finishes safe pending work. Re-running an already complete day is safe and cheap.

The same exact-name rule holds on a retry: a differently spelled Clip inside a Person Folder — including a case-only mismatch — stays where it is and is reported, and matching Clips or other independent people can still finish. A differently cased day file at the top never finishes another spelling's folder and is not adopted or moved aside. If the exact final filename is already occupied, including by a different-case alias when the copy destination folds case, both the existing file and the Originals stay untouched and the exact conflict is reported. A verified exact output can still recover only the exact Originals its receipt proves; a case-only change without that proof keeps the files and receipt in place.

## 9. Retrieve an Original without replacing anything

The recovery copy stays in place. Retrieve by copying it to a separate private folder, and refuse to overwrite any existing destination. There is no restore command and no automatic replacement.

1. Find the recovery folder by reading the receipt path reported by the run, or list the recovery area:

```sh
find "$HOME/tg-ui-automation-staging/.cleanup-recovery" -name receipt.json -print
```

2. Open that `receipt.json` to see the recorded original relative path, for example `Alice/Alice_20260105_010203.mp4`.

3. Create a new private destination folder. This should be a fresh name; `mkdir` without `-p` fails if the folder already exists, which protects an occupied destination.

```sh
mkdir -m 700 "$HOME/tg-ui-automation-retrieved-20260105"
```

4. Check the destination file does not exist, then copy the recovery copy into the new folder. Do not move or delete the recovery copy.

```sh
test ! -e "$HOME/tg-ui-automation-retrieved-20260105/Alice_20260105_010203.mp4"
cp -p "$HOME/tg-ui-automation-staging/.cleanup-recovery/<token>/Alice/Alice_20260105_010203.mp4" \
  "$HOME/tg-ui-automation-retrieved-20260105/Alice_20260105_010203.mp4"
```

The retrieved file is now a separate copy without replacing any file. Keep both the retrieved copy and the recovery copy. Retrieval also checks the recovery copy's exact recorded path and its content hash from the receipt; a case-only rename or content change is refused and the files are preserved. For an intentional restore into a Day Folder, choose an empty destination or a different location; never restore over the current contents.

## 10. Wrong-platform refusal example

Only `daily_cleanup.py` is supported on Termux. The Windows automator `main.py` and the other unsupported commands refuse all forms, including `--help`, before Windows imports, settings, logs, scans, or file changes. They print one line to standard error and exit `1`:

```sh
python "$HOME/tg-ui-automation/main.py" --help
# This command only runs on Windows. On Termux, only manual Daily Cleanup is supported.
# exit code: 1
```

The same refusal applies to `record_streams.py`, `move_old_recordings.py`, and `sort_legacy_participant_recordings.py` when present, and to `ffmpeg_cmd.ps1` if it is run from a copied full checkout. The helper scripts also refuse when started with `python -m`. Importing one directly raises an import error with the same reason.

## 11. Phone verification

The separate checklist in the project checkout at `termux/PHONE_VERIFICATION.md` lists the device-only checks for default and keep-mode runs, generated media, spaces and Unicode paths, mixed and rotated pictures, absent/empty/corrupt audio, missing header duration, no-replacement moves, competing runs, cancellation, killed-parent exclusion, interruption and retry, and actual Original retrieval.

On 2026-12-20 the authorized Termux phone was checked over SSH with generated media only. Default recovery, keep mode, spaces and Unicode paths, mixed and rotated pictures, absent/empty/corrupt audio, no-replacement refusal, competing invocations, Ctrl+C, killed-parent lock inheritance, retrieval, low-space refusal and permission failure passed; the checks found and fixed source-timing, empty-sound, corrupt-sound and installer line-ending defects. Two checklist items remain covered by automated tests rather than a timed phone run: a true no-header-duration fixture (FFmpeg 9.1 still reported a duration for the generated fragmented file) and interruption exactly between publication and Original moves. Use generated fixtures only; never run cleanup, decode, export, or view the confidential samples.

The exact-username behavior — two distinguishable case variants with separate receipts, duplicate marks and competing claims, a case-only external rename with and without corrected proof, and interrupted publication — is covered by automated tests on Windows. The matching run on the Termux device is still pending and is not claimed as passed here.
