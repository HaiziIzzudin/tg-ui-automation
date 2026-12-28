# 19-13 Rollout readiness handoff per recording root

Status: **deterministic acceptance rerun completed; production verification and per-root cutover remain pending**. This ticket produced no production change. No production recording root, capacity profile, real user recording or Windows share was enrolled, modified or removed. The evidence below proves tested behavior on disposable data. It does not prove that any particular production root is covered, unshared, enrolled, or safe to mutate.

Machine-readable and reproducible companion records:

- `docs/verification/19-live-windows-writer-safety.md` and `docs/verification/19-live-windows-writer-safety.json` (produced by `tools/verify_19_writer_safety.py`)
- `docs/verification/19-live-gpu-and-operator-guide.md` and `docs/verification/19-live-gpu-and-operator-guide.json` (produced by `tools/verify_19_gpu_and_flow.py`)

## 1. Observed live evidence summary

These are summaries of the existing records; the exact JSON files remain the source of truth. The live records were made on the same Windows 11 machine, in separate runs, with generated media and disposable roots.

### 1.1 Windows writer safety (ticket 19-09)

Record: `docs/verification/19-live-windows-writer-safety.md` / `.json`.

Observed environment:

- Run time (UTC): `2026-12-28T07:02:50+00:00`
- Platform: `Windows-11-10.0.26200-SP0` (Windows version `10.0.26200`)
- Python: `3.12.10` (`MSC v.1943 64 bit (AMD64)`)
- FFmpeg: `C:\Users\user\AppData\Local\Microsoft\WinGet\Packages\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe\ffmpeg-9.0-full_build\bin\ffmpeg.EXE`
  - `ffmpeg version 9.0-full_build-www.gyan.dev Copyright (c) 2000-2026 the FFmpeg developers`
  - `built with gcc 16.1.0 (Rev2, Built by MSYS2 project)`
- Disposable live root base: `C:\ProgramData\OpenCode-19-09-100480-56d12008`
- Control store: `C:\Users\user\AppData\Local\Temp\opencode\verify19-scratch-100480-56d12008\control-store`
- Generated media: 40 seconds of H.264/AAC `testsrc`+`sine`, 2-second HLS segments, served from a throttled local HTTP server.
- A disposable root under `C:\Users\user\AppData\Local\Temp\opencode` was correctly refused because Windows share `user` exposes `C:\Users\user`. Enrolled disposable roots were placed under `C:\ProgramData` instead. All disposable roots, scratch and generated media were removed (`kept: false`).

Live writer cases and outcomes (all reported `status: "passed"`):

| Case | Observed result |
| --- | --- |
| Handle inheritance and continued protection through segment opens | Real shipped recorder + real FFmpeg child kept the Alice finish probe busy across launcher handle release and later segment opens; an unrelated Bob group could acquire its own scope. After graceful stop confirmed child exit, Alice acquired the scope. |
| Reconnect after actual child exit | Probe stayed busy until `supervise` noticed the killed child, then became available; a new child PID started and held exclusion; after graceful stop it was released. |
| Parent death before job assignment | Hard-killed launcher left the FFmpeg child alive and the Alice probe busy; terminating the surviving child released the scope. |
| Parent death after job assignment | Hard-killed launcher closed the job object and the child exited; probe was released only after the child was gone. |
| Screen-recording namespace | Screen-style writer (empty Person name, Day Folder top) kept the screen namespace busy while a disjoint named-group finish still acquired its scope; after stop the screen namespace was released. |
| Controlled reboot boundary (simulated by hard process death) | Hard-killing the holder released kernel handles; the same finish probe acquired the scope even with 23 stationary `.lock` files left in the control store. Actual OS reboot was not performed. |
| Shared and unenrolled roots | Temp root under Windows share `user` refused with share-exposure reason; unenrolled disposable root refused with `cleanup is inspection-only`. |

One live writer defect was found and fixed in ticket 19-09: a failed `--merge-leftovers` publication after the new file was moved/proved then rolled back raised `NameError: name '_record_still_in_ledger' is not defined` instead of returning a clean hold. Fixed in `core/cleanup_engine.py` with regression test `test_merge_leftovers_before_and_after_durable_replacement_keeps_old_result` in `tests/test_ticket_09_writer_safety.py`. Deterministic focused suite for 19-09 then passed 170 tests; cleanup-engine suite passed 177.

### 1.2 Live GPU overlap and operator flow (ticket 19-12)

Record: `docs/verification/19-live-gpu-and-operator-guide.md` / `.json`.

Observed environment:

- Run window (UTC): `2026-12-28T12:07:09Z` to `2026-12-28T12:15:20Z`
- Platform: `Windows-11-10.0.26200-SP0` (build `10.0.26200`); host id `HZK-PC`; Python `3.12.10 (MSC v.1943 64 bit)`
- FFmpeg: same path/binary as above, version `9.0-full_build-www.gyan.dev`, executable SHA-256 `05f4251bce9293c2ab492cb17ca7724a0ffd0d06c881ba2ee83b82a89c2fc740`
- Adapters:
  - **AMD RadeonT 660M** (`AMF`): `PCI\VEN_1002&DEV_1681&SUBSYS_3AF817AA&REV_C9\4&23FBA460&0&0041`; adapter key `pci-2e034031d045ffd945ca7fe71707aa6bb79d012508174221ed0064519f0bc2db`; driver version `32.0.21045.35002`; DXGI selector `0`; binding `d3d11va dx:0`; target `pci-2e.../hevc_amf/wide`; recipe digest `94fb5ba0f7181319743a9122e5543141f99d9aabd80e0f72162342a14bb72623`
  - **NVIDIA GeForce RTX 3050 Laptop GPU** (`NVENC`): `PCI\VEN_10DE&DEV_25A2&SUBSYS_3AF817AA&REV_A1\4&916989F&0&0009`; adapter key `pci-68a45cf1fe2ba4bd6c37c8fa6a86bf76b5db5c920fa7c6e3ff7eb74a975288bd`; driver version `32.0.16.1062`; DXGI selector `1`; CUDA selector `0`; binding `-gpu 0`; target `pci-68a.../hevc_nvenc/wide`; recipe digest `eb673511b025e00bce4c800e835a48080556202bcc9ccb2d984e10765933a3f7`
- Fixture: `ffmpeg-lavfi-gradients-testsrc2-v2` version `2`, seed `20261228`, 6000 pictures at 30/s (200 s), 48000 Hz stereo sound; wide 960x540, portrait 540x960, square 960x540.
- Disposable overrides: `LOCALAPPDATA`, `TEMP` and recording-exclusion control store redirected to `C:\Users\user\AppData\Local\Temp\opencode\verify19-gpu-52596-d63cdc26`; `CLEANUP_GATE=off` and `CLEANUP_GATE_SETTLE_SECONDS=0` only for these disposable runs. Nothing changed in default gate behavior. Disposable roots under `C:\ProgramData` were removed; scratch removed (`scratch_removed: true`).

Passed live results:

| Case | Observed result |
| --- | --- |
| AMD `hevc_amf/wide` two simultaneous encodes on one adapter | Measurement and full `--process` passed. Two clean repeats, both workers bound to `d3d11va dx:0`, genuine overlapping picture progress, 6000 decoded pictures and sound proof each. Process peak simultaneous video encodes `2`, effective approved limits total `2`, AMD `2`, target `2`; 3 same-target overlaps observed. |
| NVIDIA `hevc_nvenc/wide` two simultaneous encodes on one adapter | Verified in exploratory live run during ticket 19-12 (all four children bound, ~36 s overlapping picture progress over two repeats, 6000 decoded pictures and sound proof each). The final reproducible script uses AMD for its pair case. |
| AMD `hevc_amf/wide` + NVIDIA `hevc_nvenc/wide` joint plan | Measurement and `--process` passed. Joint vector `{AMD wide: 1, NVENC wide: 1}` approved; process peak `2` (`hevc_amf: 1`, `hevc_nvenc: 1`); one cross-adapter overlap pair `0.469 s`; groups latched different adapters; path with spaces and apostrophe passed. |
| Single baselines for both wide H.265 targets | Passed in measurement baseline rows. |
| Copy-only wide H.264 (`1280x720` source) | Passed in both process runs (no encoder job). |
| Early publication / staged and final proofs / day note | Passed: short Ben and copy-only Cara published before long Ava finished; staging scratch removed; final-name proof and day note recorded; Originals recycled; solely disposable final roots removed. |
| Public command validation (no hardware probe/profile writes on refusal) | 14 deterministic public-command cases passed; `--ultra-parallel` refuses `--merge-leftovers` (exit `2`) before media or Day Folder access (also covered by pytest and `tools/verify_19_gpu_and_flow.py`). |

Five live/end-to-end defects were found and fixed in ticket 19-12 with regression tests in `tests/test_ticket_12_live_and_guide.py`:

1. Fixture generator passed unsupported `testsrc2:seed=` to FFmpeg 9.0; replaced with seeded gradients blended with `testsrc2` (`core/capacity_measurement.py`).
2. Concurrent measurement child diagnostic buffers shared a closure variable; fixed per-child drain buffer (`core/capacity_measurement.py`).
3. All groups latched the first sorted adapter under a joint plan; fixed per-group target latches/headroom accounting (`core/ultra_process.py`).
4. Ultra `--process` skipped normal rotating cleanup logging; logging now configured after capacity snapshot identification passes (`core/ultra_process.py`).
5. Driver version was empty in measured evidence; added class-key `DriverVersion` fallback (`core/capacity_measurement.py`).

### 1.3 Unresolved failures in the live records

- **None in the final recorded live runs** after the fixes above. Exploratory failures fixed during tickets 19-09 and 19-12 are listed in their records.
- Real Windows OS restart was **not performed**; the reboot boundary was simulated by hard process death (writer record).
- Live GPU runs used generated media and disposable roots; no real production recordings or real Telegram streams were used.

### 1.4 Hardware and recording locations not verified

Do not treat these as ready for mutation:

- **All production recording roots and real user recordings**: never enrolled, read or touched in either live record. Every root's local physical identity, share exposure, writer coverage and enrollment remain per-root checks.
- **Hardware not live-verified**:
  - portrait and square Box recipes on AMD/NVIDIA (deterministic tests only);
  - `h264_nvenc` / `h264_amf` as live capacity targets (deterministic tests only);
  - Intel QSV any Box (no supported physical Intel adapter on this machine);
  - identical-model physical GPU pairs (only one AMD and one NVIDIA physical adapter present);
  - Media Foundation, Vulkan and VAAPI backends (outside this build; no proved binding);
  - vendor encoder telemetry and any claim of machine maximum, speedup or whole-day throughput;
  - sustained capacity beyond the generated 200-second fixture and tested vectors.
- **Writer cases not live-verified**:
  - real Windows OS reboot (hard process death only);
  - real Telegram live stream (local generated HLS fixture only);
  - real desktop screen capture (screen-style generated-media writer only);
  - real production or mapped/remote/UNC network shares (local share-exposure and unenrolled-root refusal were exercised);
  - aliases, case-sensitive siblings, cross-folder groups, protected closeout, promotion interruption and `--merge-leftovers` interruption were exercised with deterministic disposable fixtures and fake tools, not live production recordings.

### 1.5 Boundary statement

**Deterministic tests and the live evidence above do not substitute for per-root verification.** Passing these suites does not mean a production recording root is enrolled, locally exclusive, free of old/unmanaged/remote writers, covered for every writer and finish route, or safe to mutate. Any unproved root stays inspection-only. Cleanup must not be allowed to mutate it.

## 2. Post-integration deterministic rerun

Run on `2026-12-28` in worktree branch `ticket/19-13-rollout-readiness` at integration tip `c0c63d7` (includes tickets 19-01 through 19-12). The checkout has no worktree-local `.venv`; commands used the existing main checkout virtual environment's Python `3.12.10` (`C:\Users\user\Documents\tg-ui-automation\.venv\Scripts\python.exe`). No code changes were made before this rerun; all failures below are baseline on the integration tip.

### 2.1 Focused suites that passed

Primary focused acceptance set (Windows CLI/command, recording exclusion/claim, protected finish, promotion recovery, hardware retry/capacity, gate, trigger, reboot, merge-leftovers, parallel cleanup, ultra mode, staging, contention, day-wide and live/guide document tests):

```powershell
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider tests/test_ticket_09_writer_safety.py tests/test_recording_exclusion.py tests/test_ticket_06_protected_finish.py tests/test_guarded_promotion_recovery.py tests/test_promotion_recovery.py tests/test_merge_leftovers.py tests/test_exact_clip_groups.py tests/test_recording_claims.py tests/test_hardware_retry.py tests/test_parallel_cleanup.py tests/test_daily_cleanup.py tests/test_cleanup_trigger.py tests/test_planned_reboot.py tests/test_reboot_force_hung_workers.py tests/test_reboot_handoff_scoping.py tests/test_ticket_10_day_wide.py tests/test_ticket_12_live_and_guide.py tests/test_ultra_parallel.py tests/test_ultra_process.py tests/test_ultra_staging.py tests/test_ultra_contention.py tests/test_capacity_measurement.py tests/test_capacity_review.py
```

Result: **519 passed** in `29.61 s`.

Expanded engine/hardware/gate coverage:

```powershell
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider tests/test_hardware_encoding.py tests/test_cleanup_engine.py tests/test_cleanup_checks.py tests/test_merge.py tests/test_guide_and_integration.py tests/test_gate_facts.py tests/test_gate_settings.py tests/test_processing_gate.py tests/test_one_run_settles.py tests/test_ticket_06_protected_finish.py tests/test_exact_clip_groups.py
```

Result: **561 passed** in `115.84 s`.

Ultra rejects the merge-leftovers combination: verified by `tests/test_ultra_parallel.py` (`--ultra-parallel --merge-leftovers` rejected before day access) and `tests/test_ticket_12_live_and_guide.py` / `tools/verify_19_gpu_and_flow.py` public-command validation. Standalone ordinary, hardware-only and manual `--merge-leftovers` behavior retains its guarded route and passes `tests/test_merge_leftovers.py`.

### 2.2 Android / Termux regression

All Termux suites:

```powershell
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider tests/test_termux_*.py
```

Result: **367 passed, 11 failed, 1 skipped**. All 11 failures are in `tests/test_termux_platform.py` and are a pre-existing baseline defect described below. Every other Termux suite passed.

### 2.3 Full pytest suite

```powershell
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider
```

Result: **4154 passed, 15 failed, 2 skipped** in `721.77 s` (`12:01`).

No new failures were introduced by this ticket (which changes only this document). The 15 baseline failures break down as follows:

| Baseline failure(s) | Classification and cause |
| --- | --- |
| `test_termux_platform.py` — 10 direct/module launch refusal cases for `sort_legacy_participant_recordings.py`, 1 direct-import refusal case, 1 copied-checkout refusal case (11 total) | **Pre-existing baseline defect** on `c0c63d7`: the sorter `sort_legacy_participant_recordings.py` exists in the checkout and is listed as a supported Windows launcher, but it does not use the `platform_entry` Android refusal guard. The test expects refusal with exit code `1` and the Windows-only reason; the sorter instead shows argparse help/errors or imports fail. Not caused by tickets 19-01..19-12. |
| `tests/test_recording_policy.py::TestPolicySettings::test_local_path_must_be_absolute_and_outside_repo` — 2 cases (`policy.json`, `nested\policy.json`) and `tests/test_recording_policy_github.py::TestGitHubSettingsValidation::test_invalid_applicable_settings_hold_starts_and_ignore_unused_source` — 1 cache-path case | **Environmental to this worktree**: these tests hard-code the main checkout path `C:\Users\user\Documents\tg-ui-automation\...` as an "outside repo" invalid path. Running from the worktree `C:\Users\user\.local\share\opencode\worktree\66246c\ticket-19-13` makes that path genuinely outside this worktree's repo, so the setting is accepted. Not caused by this effort. |
| `tests/test_honest_outcomes_and_safe_reruns.py::test_pictureless_voice_settles_without_black_rescue_through_entry` — 1 case | **Pre-existing baseline defect** on `c0c63d7`: for a sound-only voice Clip with rescuing disabled, the engine log says the Originals are kept, but the Original was recycled and folder removed; the test expects the voice Clip bytes to remain. Not introduced by tickets 19-01..19-12. |

One baseline failure is an unaddressed cleanup correctness issue (sound-only voice Original recycled despite "Originals are kept"). It is outside this ticket's rollout-handoff code changes and should be handled as a separate bug before any production activation that could encounter that case.

## 3. Per-root cutover checklist

Repeat this for **each** recording root. Do not batch-enroll roots. Stop and leave the root inspection-only if any step cannot be positively confirmed. Production execution requires separate authorization; placeholders such as `<root>` and `<day-folder>` are facts only the owner can supply.

### Step 1 — Inhibit old launch, relaunch and manual writers

- [ ] Disable the Windows Task Scheduler **At log on** task that runs `launch-automator.cmd` (and any other scheduled task, startup shortcut, script or service that starts `main.py`, `launch-automator.cmd`, `record_streams.py`, `daily_cleanup.py`, `move_old_recordings.py` or `sort_legacy_participant_recordings.py`). Record the exact task name and action.
- [ ] Stop the running Automator (`main.py`) and confirm it is not restarted by any watcher, wrapper or scheduled task. Prevent its own recording, List Recorder, automatic Daily Cleanup, planned reboot and Telegram relaunch activity.
- [ ] Inhibit all manual writers/cleanup entry points that can reach `<root>`: old or alternate checkouts, `record_streams.py`, `main.py` recorder, `daily_cleanup.py` (ordinary, `--hardware-only`, `--merge-leftovers`, `--ultra-parallel --process`), `move_old_recordings.py` and `sort_legacy_participant_recordings.py`. Include copies on other machines, remote sessions and anyone with share access.
- [ ] Quiesce or remove access for every old/unmanaged/remote writer: check all Windows shares exposing `<root>` (including hidden shares and admin shares), network logins/remote agents, syncing/backup/antivirus/automation tools that write into recording folders. An old pre-upgrade recorder does not understand the exclusion protocol.
- [ ] Confirm **actual exit**, not just a click or closed window:
  - no `python` process running `main.py`, `record_streams.py`, `daily_cleanup.py` or helper launchers for this root;
  - no FFmpeg/ffprobe/OBS/recorder child still writing;
  - no new Clip or file appears in `<root>` during an observation interval;
  - any hung or orphaned writer is terminated safely and rechecked. If a controlled reboot is needed, keep the scheduled task and old launchers disabled through and after reboot, then recheck processes and file activity before proceeding.
- [ ] Record process/task checks and the person/time of confirmation. Keep the root read-only/inspection-only throughout.

### Step 2 — Deploy all participating writers and cleanup together

- [ ] Deploy one coherent checkout/version to every participating program: Automator (`main.py`), recorder (`record_streams.py` and recorder core), cleanup (`daily_cleanup.py` and cleanup core), launcher (`launch-automator.cmd`), scheduled task path, and any Termux/Android code if that computer shares components. Do not leave a mix of old recorder and new cleanup, or old cleanup and new recorder, able to reach `<root>`.
- [ ] Confirm every deployed writer/finish route uses the new managed-local-root enrollment and shared recording exclusion guard (including automatic cleanup, trigger, recovery, hardware-only, merge-leftovers, empty-folder closeout and ultra process). Ultra `--ultra-parallel` must reject `--merge-leftovers`; do not reinterpret it as ordinary cleanup.
- [ ] Confirm the deployed programs use the same compatible protocol version (`managed-local-recording-root-v1`, writer protocol `v1`) and same local machine-wide control store outside `<root>` (default `%ProgramData%\TelegramAutomator\RecordingExclusion`). Do not copy or hand-edit lock/enrollment files.

### Step 3 — Verify physical root identity and write coverage

- [ ] Confirm `<root>` is a real local folder on a fixed local drive (not UNC, mapped/remote drive, network share, cloud-sync folder, or symlink/junction to another location). Verify the final local path and directory identity; note volume serial/physical identity in the deployment log.
- [ ] Confirm no ordinary Windows share exposes `<root>` (or a parent folder) to another host. The enrollment validator refuses share-exposed, UNC, mapped/remote and non-local paths; do not bypass or edit around a refusal.
- [ ] Confirm the control store is local, usable, disjoint from `<root>`, and protected from non-admin writers.
- [ ] Verify write coverage for every route that can mutate `<root>`: latest deploy uses exclusion for named groups, screen/unnamed namespace, Day Folder topology changes, retained input handles, promotion/rollback and closeout; old/unmanaged/remote writers cannot reach it (Step 1). Check case-sensitive siblings, aliases/junctions and cross-folder source groups where they exist in this root.
- [ ] Read-only check: run the deployed readiness/inspection path and confirm refusal messages say inspection-only for unenrolled roots, and nothing changes while checks run. Do not use a Day Folder run as a test on production data.

### Step 4 — Explicitly enroll before mutation, under serialized deployment control

- [ ] With all old and managed writers/cleanup still inhibited, no active cleanup/recording operation on this root, and deployment control serialized (one person/process doing enrollment and recording the result), explicitly enroll `<root>`. The enrollment creates no marker inside the recording tree; it writes the machine-wide authority record keyed by physical root identity.
- [ ] Verify read-only validation returns the enrollment record for `<root>`. Record the physical identity, enrolled time, deploy version/hash and operator. Do not proceed if validation fails for any reason.
- [ ] A recorded command example (run only under the explicit authorization and conditions above):

```powershell
# Explicit enrollment (mutates the machine-wide authority, not the recording tree)
.\.venv\Scripts\python.exe -c "from core import recording_exclusion as r; print(r.enroll_recording_root(r'<root>'))"

# Read-only validation
.\.venv\Scripts\python.exe -c "from core import recording_exclusion as r; print(r.validate_recording_root(r'<root>'))"
```

### Step 5 — Allow managed writers and guarded cleanup; keep inspection available

- [ ] Only after Steps 1–4 pass, allow the managed Automator/writers and guarded cleanup for `<root>`. Keep old software/writers disabled.
- [ ] Where the root has a historical Recording Claim and/or first-Clip filename reservation, verify the historical-claim reproduction: leave the saved ownership/reservation in place, confirm the old writer has stopped, and confirm cleanup can publish/prove/record/recycle while only the original owner can later reclaim its slot. Never delete ownership or first-Clip reservations as a cutover shortcut. Do this only under authorization with disposable or approved verification scope; if not authorized, list it as owed before broad use.
- [ ] For opted-in ultra-parallel on this root, measure and approve separately on this machine with the operator guide (`docs/verification/19-live-gpu-and-operator-guide.md`); do not assume measured limits from another machine or Box. Keep approval exact and per-profile.
- [ ] Watch the first authorized runs for holds; any recording guard, enrollment, identity, proof or coverage failure leaves the root held/inspection-only. Never force past a hold or fall back to old software/software encoding.

## 4. Rollback checklist (reverse safe order)

Use this when a root must leave managed rollout. Keep old writers inhibited until the end. Do not delete lock or enrollment files by hand, and do not kill children in the middle of a protected mutation.

- [ ] **1. Close admission / stop new managed work.** Disable triggers, scheduled tasks and launchers so no new managed recording, automatic or ultra cleanup starts for `<root>`. Let already-started managed operations reach their safe boundary. Keep old/pre-upgrade software and unmanaged writers inhibited.
- [ ] **2. Invalidate enrollment.** Remove the root's enrollment through the authority API:
  ```powershell
  .\.venv\Scripts\python.exe -c "from core import recording_exclusion as r; print(r.invalidate_recording_root(r'<root>'))"
  ```
  If invalidation reports `RecordingRootEnrollmentBusy` because an active managed operation holds the authority lock, do not force it: keep new admission closed, continue the drain in Step 3, and retry invalidation until it succeeds. Once removed, no new managed writer/cleanup scope can validate for `<root>`, and existing scopes fail closed at their next verification.
- [ ] **3. Drain managed work and own children, and confirm exit.** Let active managed work finish or stop cleanly at its safe boundary; stop/reap all owned children and confirm actual exit of recorder/FFmpeg/cleanup processes for `<root>`. Confirm no new files are being written and no managed operation remains active. Preserve durable promotion records, notes and any recovery-owned artifacts; do not reconstruct or delete them by guess.
- [ ] **4. Only then allow old software or writers.** After enrollment is invalidated and every managed operation and owned child is confirmed gone, old software/writers may be restored if the operator chooses. Re-enabling old software re-exposes the root to unguarded writers until it is enrolled and cut over again. If any managed work cannot be safely drained, keep both old and managed mutation inhibited and keep inspection-only until resolved.

## 5. Pending / owed before production activation

The following remain owed and are placeholders for the owner/deployment, not silently assumed:

- Real production root paths and their local physical identity/share-exposure verification: `<root-1>`, `<root-2>`, ... (pending authorization).
- Real per-root serialized enrollment records and deployment version/hash log (pending authorization; no production root enrolled here).
- Real Windows Task Scheduler names, process checks and operator sign-off for each cutover/rollback (pending local inspection).
- Real Windows OS reboot behavior on the production machine (live record simulated by hard process death only).
- Live hardware capability for this machine's actual GPUs on every needed Box/encoder: portrait/square recipes, H.264 hardware targets where needed, Intel QSV, identical-model multi-GPU pairs, and any real desktop-capture/Telegram-stream edge cases (pending separate live measurement/verification where applicable).
- Historical Recording Claim/first-Clip reproduction on any production root with existing claims (pending authorization; never delete ownership/reservations).
- The baseline sound-only voice cleanup failure noted in section 2.3 should be resolved or explicitly constrained before activation on roots that can contain such Clips.
