# 19-09 live Windows writer-safety verification record

Status: **live writer checks passed on Windows 11 with real FFmpeg and generated media**. Deterministic cleanup/writer cases also passed. No production recording root was enrolled or touched. The machine-readable companion record is `docs/verification/19-live-windows-writer-safety.json`.

## Environment observed

- Run time (UTC): `2026-12-28T07:02:50+00:00`
- Platform: `Windows-11-10.0.26200-SP0` (Windows version `10.0.26200`)
- Python: `3.12.10` (`MSC v.1943 64 bit (AMD64)`)
- FFmpeg: `C:\Users\user\AppData\Local\Microsoft\WinGet\Packages\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe\ffmpeg-9.0-full_build\bin\ffmpeg.EXE`
  - `ffmpeg version 9.0-full_build-www.gyan.dev Copyright (c) 2000-2026 the FFmpeg developers`
  - `built with gcc 16.1.0 (Rev2, Built by MSYS2 project)`
- Disposable live root base: `C:\ProgramData\OpenCode-19-09-100480-56d12008`
- Control store: `C:\Users\user\AppData\Local\Temp\opencode\verify19-scratch-100480-56d12008\control-store`
- Generated media: local HLS fixture in the same temp scratch folder (40 seconds of H.264/AAC testsrc+sine, 2-second HLS segments), served to FFmpeg through a throttled local HTTP server.
- Note about root placement: a disposable root under `C:\Users\user\AppData\Local\Temp\opencode` was **correctly refused** by enrollment because this machine publishes Windows share `user` for `C:\Users\user` (`the recording root ... is exposed by the Windows share 'user'`). For the enrolled live cases, the script used a short-lived disposable folder under `C:\ProgramData` instead; generated media, control store and scratch stayed in the temp folder. The script removes both locations afterwards unless `--keep` is passed.

## Live Windows writer observations (real shipped recorder and real FFmpeg child)

| Case | Outcome | Observed events |
| --- | --- | --- |
| Handle inheritance and continued protection through segment opens | **passed** | Launcher started FFmpeg child PID `68588`; first Alice Clip `Alice_20260105_150254.mp4` opened while launcher and child were alive; Alice finish probe was busy, while unrelated Bob group acquisition succeeded. Launcher closed its own copies of the exclusion handles; Alice probe stayed busy and a further segment file `Alice_20260105_150256.mp4` opened while the child was still alive. Graceful stop returned true, child exited, and the Alice probe then acquired the scope. |
| Reconnect after actual child exit | **passed** | First FFmpeg child PID `137608` was terminated externally (`exit_code=1`, process gone). Before `supervise` noticed the exit, the Alice probe remained busy. After `supervise` noticed it, status became `waiting-to-retry` and the probe acquired the scope. The next `supervise` launched a different child PID `42336`; probe was busy during the new child, then acquired after graceful stop confirmed the second child exited. Output retained in the disposable root: `Alice_20260105_150302.mp4`. |
| Parent death before job assignment | **passed** | Launcher PID `45316` wrote marker at the `before_job_assignment` stage with FFmpeg child PID `22724`. Alice probe was busy while launcher lived. Launcher was hard-killed (`exit_code=1`, launcher gone); the FFmpeg child **survived** and the Alice probe remained busy. The surviving child was terminated (`alive_after_terminate=false`) and the probe then acquired the scope. No output file was retained before termination. |
| Parent death after job assignment | **passed** | Launcher PID `123500` wrote marker after job assignment with FFmpeg child PID `9260`. Alice probe was busy while launcher lived. Launcher was hard-killed; the job object closed and the child exited (`child_alive=false`); the Alice probe then acquired the scope. |
| Screen-recording namespace | **passed** | Screen-style recorder (empty Person name, writing at Day Folder top) wrote `20261228_150311.mp4`. While it ran, the screen-namespace probe was busy and a named-group finish probe for Alice still acquired its disjoint scope. After graceful stop, the screen-namespace probe acquired the scope; child exited. |
| Controlled reboot boundary (simulated by hard process death) | **passed** | Holder process PID `129424` held a writer scope; Alice probe was busy. Hard-killing the holder released the kernel handles; the same probe then acquired the scope even though 23 stationary control-store `.lock` files remained on disk. Actual OS reboot: **not performed** (marked unverified below). |
| Shared and unenrolled roots | **passed** | A temp root under the Windows `user` share was refused with the share-exposure reason above. An unenrolled root under the disposable ProgramData base was refused with `cleanup is inspection-only`. |

All live cases reported `status: "passed"`. Retained output files were only inside the disposable live root and were removed at the end: JSON disposal recorded `root_removed: true`, `scratch_removed: true`, `kept: false`.

## Deterministic writer-safety cases (disposable roots, fake children/tools)

New focused file: `tests/test_ticket_09_writer_safety.py`.

- Open input on Alice deferred only Alice (message `input Clip is still open for writing...`); Bob's day file was published and Bob's Original recycled in the same run; closing the input let Alice finish on retry.
- Empty Person Folder closeout was retained while a writer was active in that folder and recycled after the writer stopped. A durable historical claim on an empty folder did not block closeout and stayed valid.
- Screen-recording namespace held the top-level stale scratch file in place; a named group finish still completed; after screen stop the stale scratch was removed.
- Case-sensitive sibling folders `Alice` / `alice`: Alice finished while the lowercase writer stayed running and its empty folder stayed; after stop the lowercase folder was recycled.
- Day Folder junction alias: cleanup through the alias was blocked by the writer on the same physical Day Folder, with nothing moved; canonical retry finished after stop.
- Cross-folder group `Alice` in folders `One` and `Two`: holding an exclusive lock on noncanonical folder `Two` deferred the whole group without touching inputs; after release both Clips merged and recycled.
- Recreated Person Folder with changed physical identity was refused (`RecordingExclusionBusy`); while a folder was absent, the exact group exclusive hold still blocked a named writer.
- Manual `--merge-leftovers`: a final-name proof outage before durable replacement left the old day file, old note and leftover intact and removed no old result; a failed old-result recycle after durable replacement published the new file and reported `published; disposal pending`; changing the old result identity on recovery left the changed file in place and did not recycle it; restoring the exact authorized old result let recovery retire the old result and old note.

Existing deterministic coverage exercised with these focused tests includes historical ownership/reservation finish (`test_historical_claim_and_reservation_finish_keeps_ownership`), active writer vs ordinary finish (`test_ordinary_finish_defers_for_active_writer_and_runs_for_unrelated_writer`), aliases/case-sensitive group keys, cross-folder adoption, guarded promotion interruption before/after durable success with old version-1 and current version-2 records (`tests/test_promotion_recovery.py`, `tests/test_guarded_promotion_recovery.py`), and merge-leftovers pending disposal recovery (`test_ticket_06_protected_finish.py`).

## Defect found and fixed in writer safety

While exercising `--merge-leftovers` with an injected final-name proof outage, `_publish_merged_day` raised `NameError: name '_record_still_in_ledger' is not defined` when handling a failed publication after the publisher had moved/proved and then rolled back the new file. The old result and Originals stayed in place because of the publisher rollback, but the run crashed instead of returning a clean hold and preserving or cleaning its owned scratch correctly.

Fix in `core/cleanup_engine.py`: added the module-level `_record_still_in_ledger` helper (same conservative check used by the hardware publisher) so a failed merge publication keeps the staged file only when its durable promotion record still exists, and otherwise removes it and reports the ordinary failed-merge hold. Regression coverage is `test_merge_leftovers_before_and_after_durable_replacement_keeps_old_result` in `tests/test_ticket_09_writer_safety.py`.

## Commands rerun by a human

Live script (writes JSON evidence; exit 0 on all passed):

```powershell
.\.venv\Scripts\python.exe tools\verify_19_writer_safety.py --json docs\verification\19-live-windows-writer-safety.json
```

Focused deterministic suites run for this ticket: **170 passed** (`18.80 s`):

```powershell
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider tests/test_ticket_09_writer_safety.py tests/test_recording_exclusion.py tests/test_ticket_06_protected_finish.py tests/test_guarded_promotion_recovery.py tests/test_promotion_recovery.py tests/test_merge_leftovers.py tests/test_exact_clip_groups.py tests/test_recording_claims.py tests/test_hardware_retry.py tests/test_parallel_cleanup.py
```

Additional cleanup-engine suite: **177 passed** (`15.82 s`):

```powershell
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider tests/test_cleanup_engine.py
```

## Unverified or deliberately not performed

- **Real Windows OS restart**: not performed. The controlled reboot boundary was simulated by hard process death and observed kernel-handle release; stationary lock files remained and did not carry stale ownership.
- **Real live Telegram stream**: not used. Live FFmpeg checks used generated local HLS media and a throttled local HTTP fixture. The shipped recorder command path and real FFmpeg child were used.
- **Real desktop screen capture**: the screen-recording namespace check used the shipped recorder with screen-style settings (empty Person name writing at the Day Folder top) against generated HLS media, not a desktop capture device.
- **Production recording roots**: intentionally not enrolled; all roots in this record are disposable and removed.
- **Actual GPU hardware-encoding/queue behavior**: outside this ticket's writer-safety scope; covered by separate hardware/capacity tickets where applicable.
