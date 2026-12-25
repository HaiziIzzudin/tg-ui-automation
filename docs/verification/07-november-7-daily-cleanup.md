# November 7 Daily Cleanup verification record

Status: combined release verified on generated fixtures and fresh private copies. Private names, media, notes and logs are omitted here and are not committed.

## Revision and environment

- Revision verified: combined branch `feat/november-7-cleanup` at merge `2878b59` (tickets 01 through 05 merged).
- Recording tool: FFmpeg 9.0.2-full_build-www.gyan.dev; ffprobe from the same build.
- Python: 3.12.10 in the project virtual environment.
- Chosen picture encoder: Intel H.265 (`hevc_qsv`). The software encoder paths are covered by generated fixture tests as well.
- Other checks: bundled index rebuild ready; recycle helper ready; write access checked on a disposable copy.
- Test-only overrides: Processing Gate off; disk warning and stop thresholds zeroed (disk constraints ignored); Day Box 1280x720 (`LONGEST_SIDE=1280`, `SHORTEST_SIDE=720`). All cleanup choices stayed at their defaults.

## Private-copy replay record

All replays ran the normal command against fresh copies, never the live Day Folder.

| Case | Final status | New work totals | Carried/history totals | Notes |
| --- | --- | --- | --- | --- |
| Readiness check on a fresh copy | exit 0 | none (read-only) | not applicable | Ready to clean; no repair triggered. |
| Representative single Clip, no note | exit 0, day complete yes | 1 fixed, 0 merged, 1 recycled, 0 skipped, 0 healed, 0 settled | none | Published wide 1280x720 H.265 file: 332 pictures, first start 0.000000 s, last picture end 332/30 = 11.066667 s; sound retained and ends at 11.066667 s. |
| Separate source-time case, no note | exit 0, day complete yes | 1 fixed, 0 merged, 1 recycled, 0 skipped, 0 healed, 0 settled | none | Published copy: 3,782 pictures, first start 0.021354 s, end 126.221354 s; corrected source presentation timing accepted without relaxing checker bands. |
| Three single-Person-Folder copies carrying the intact old note | each exit 0, day complete yes | each handled its single present Folder and Clip: 1 fixed, 1 recycled, Folder closeout recycled | old note history retained: 107 fixed, 22 merged, 204 recycled, 96 skipped, 78 settled days | Old event rows stayed separate from fresh work; no duplicate moves or overwritten outputs. |
| One copy with no remaining Person Folder and a stale-note refusal | exit 0, day complete yes | 0 Person Folders, 0 Clips, 0 new outputs | old note history retained | Stale refusal from the note was not presented as a fresh failure; nothing was re-routed. |
| Full Day Folder with intact note | partial (no final summary or exit status recorded) | 204 Person Folders, 654 Clips discovered; run stopped partway | not applicable | Observed fresh failures included one Fixed Copy picture-count refusal (4,048 against 4,070 expected) and one healed-day arithmetic refusal; Originals stayed in place and no output was published for those groups. Other groups finished before the partial stop. Remaining historical refusals remain unclassified. |

## Generated regression evidence

Run on Windows with the media environment overrides above:

- Generated real-media changing-shape tests cover an intentional held picture across the size switch (white marker spanning consecutive grid slots), distinct picture markers on both sides, exact zero-based 30 fps grids, both fitting modes (stretch and square fit-and-pad), a multi-Clip Group File seam, repeated changes, a stable-format control, and the Intel encoder when its trial probe succeeds (skipped otherwise).
- Route-level tests cover signed, positive, negative and fractional source starts; sound needing no write; one safely corrected short-sound case; and an unproved sound-content case that holds with Originals kept.
- Authored reordered-MP4 tests cover the strict prior refusal, corrected presentation intervals and endpoint, leading empty edits, duplicate/truncated/over-limit/contradictory evidence, and refused groups keeping Originals.
- Android route tests cover standalone bundle imports, help, readiness, normal cleanup, and the old timing policy agreeing between writes and converted counts.
- Targeted review-fix suites passed: 482 passed across generated picture timing, source presentation intervals, scratch repair owner, cleanup checks/engine, merge, encoding settings and single-Clip sound correction; 20 passed in source presentation intervals after adding typed refusal assertions; standalone Termux bundle and daily cleanup suites passed; 364 passed across the relevant full route suites (daily entry, trigger, Termux entry, Day File Promotion, checks, exact recovery, exact-name groups, protection/disposition, single- and several-Clip sound recovery, bounded cleanup, locked day file). The unrelated legacy-sorter non-Windows guard was reverted as scope creep, so 11 pre-existing Android-launch refusal tests for that sorter fail; this is reported rather than shipped as an unrelated change.

## Follow-up: remaining refusal fixes

After the combined release, later fresh-copy runs still left a few groups unfinished. The causes found and fixed were:

- An MP4 that holds only sound and no picture is now treated as broken: it is left out of the day and its Original goes to the recycle bin under the same identity recheck and record order as stubs. Old notes that recorded `PICTURELESS` are rechecked and cleaned on a rerun.
- A sound decode now stops on corrupt input packets (`-xerror`), so a Clip whose trailing sound packet is cut off is healed like any other damaged Clip instead of being written with fewer pictures than its independent count.
- Re-timed picture grid extension is no longer counted twice against a Clip's sound-only tail in the day's own arithmetic (D7).
- A long watched write is no longer stopped before its first heartbeat: Windows pipes can delay ffmpeg's first progress line beyond two minutes, and a moving frame counter also counts as a heartbeat once progress reports begin.

Fresh-copy checks after these fixes: 1nyour4rea, qdien02, Aiman, Jayyy, 3k and a real old-note pictureless leftover each exited 0 with the expected recycled Originals and a completed day; the longest stalled Penang clip (641.9 s picture, 22 m 36 s declared span) completed through the normal command with the Intel encoder. Generated and targeted suites passed again (518 relevant plus 283 entry/check/watchdog tests).
