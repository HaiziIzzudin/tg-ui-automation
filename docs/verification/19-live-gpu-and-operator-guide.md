# 19-12 Live GPU overlap evidence and ultra-parallel operator guide

Status: **live Windows GPU checks, end-to-end disposable runs and operator guide for the opted-in ultra-parallel mode**. The machine-readable companion record is `docs/verification/19-live-gpu-and-operator-guide.json`, produced by `tools/verify_19_gpu_and_flow.py` on disposable generated media. No production recording root, production capacity profile or real user recording was used.

## 1. Operator guide: measure, edit, review, approve, process, refresh

This mode is manual, Windows-only and one run at a time. It is not enabled by a saved switch, automatic cleanup or any environment default. Android and legacy tools are separate.

### Commands in order

Run these from the checkout in PowerShell:

```powershell
# 0. Help shows examples before probing or writing anything
.\.venv\Scripts\python.exe daily_cleanup.py --ultra-parallel --help

# 1. Identify hardware only. No benchmark, no Day Folder, no profile, no log.
.\.venv\Scripts\python.exe daily_cleanup.py --ultra-parallel

# 2. Measure disposable samples and write a proposed profile (no recordings touched)
.\.venv\Scripts\python.exe daily_cleanup.py --ultra-parallel --measure-capacity --capacity-profile my-gpu
# Optional explicit tested vector: repeat --trial TARGET=COUNT using keys from step 1.
.\.venv\Scripts\python.exe daily_cleanup.py --ultra-parallel --measure-capacity --capacity-profile my-gpu --trial "pci-<adapter>/hevc_nvenc/wide=2"

# 3. Optional read-only review after editing policy.json (or to get a fresh review ID)
.\.venv\Scripts\python.exe daily_cleanup.py --ultra-parallel --review-capacity --capacity-profile my-gpu

# 4. Explicitly approve the exact review ID printed by measurement or review
.\.venv\Scripts\python.exe daily_cleanup.py --ultra-parallel --approve-capacity REVIEW_ID --capacity-profile my-gpu

# 5. Explicitly process one chosen Day Folder
.\.venv\Scripts\python.exe daily_cleanup.py --ultra-parallel --process --capacity-profile my-gpu "D:\Videos\Recordings-20261201\Clips-20260105"
```

`--capacity-profile` is optional and defaults to `default`. The profile is stored in `cleanup-capacity\NAME\` inside this project folder. The only editable file is `policy.json`; `evidence-<measurement-id>.json` and `approval.json` are program-written.

### What each status means

- **Identification only**: bare `--ultra-parallel` listed candidate hardware. No benchmark, no Day Folder read, no capacity measured or approved, no cleanup started.
- **Ready without processing**: measurement wrote a valid positive proposal pending review, or review/approval passed. No recording was processed. Measurement never approves and approval never processes.
- **Finished**: `--process` finished every eligible group for the chosen Day Folder with exit code `0`; final files are proved and recorded, and authorized Originals were recycled.
- **Published; disposal pending**: a final file was proved and recorded at its final name, but recycling an Original or folder was held. The result stands; a later run can retry authorized disposal after fresh proof.
- **Unfinished**: a group or run held, stopped or could not finish. Every Original of an unfinished group stays in place. The run ends with exit code `1` unless the input or profile was malformed (`2`).

### Realistic `policy.json` edit

The numbers below are an example for the two-adapter machine in this record, not a startup default. Keys and adapter names must come from the inventory and evidence for that machine; never edit `measurement_id` or `evidence_digest`. Only change the `requested` rows:

```json
{
  "schema_version": 2,
  "measurement_id": "<canonical UUID from the evidence>",
  "evidence_digest": "<64 lowercase hex characters from the evidence>",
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
}
```

Rules that matter while editing:

- Each row is one adapter, encoder and output picture size. `slots` is that row's maximum simultaneous encodes; `0` disables a row. The total limit and each adapter's limit are calculated automatically from the rows. Each row and the calculated total accept up to 128 slots; larger numbers are refused as malformed.
- Source videos can have any aspect ratio. The cleanup normalizes each day into its selected output box; the `picture` value shows that box's `WIDTHxHEIGHT` (from `LONGEST_SIDE` and `SHORTEST_SIDE`), not an assumption about source proportions.
- Requesting more than a jointly measured passing vector is refused with a reason, never silently clamped. Measure a different vector (or increase with a new `--trial` measurement) if you need more.
- Formatting changes and explicit zero entries do not invalidate approval. Changing an effective slot count, or refreshing the measurement, invalidates the old approval.
- A row covers exactly one physical adapter, encoder, output picture recipe and binding. An uncovered picture size or special repair recipe holds that group instead of substituting a recipe or software.

### Refresh an out-of-date plan

Repeat measurement on the same profile:

```powershell
.\.venv\Scripts\python.exe daily_cleanup.py --ultra-parallel --measure-capacity --capacity-profile my-gpu
```

Without `--trial`, refresh repeats the same stored plan strategy and target ceiling. With `--trial`, it runs the new explicit vector. New evidence is published before the profile pointer changes; the old approval is removed and never carried to changed evidence. Review the new numbers, edit if needed, then approve the new review ID and run `--process` again. If no row passes, the previous complete profile stays intact and no capacity is granted.

### Identification gate versus Processing Gate

- The **identification gate** is the startup check for capacity: explicit `--process`, readable valid profile files, matching current approval, positive jointly proved limits, matching machine/tool/driver/recipe identities, and fresh serial one-job binding of every enabled target. It runs **before** the Day Folder is inspected. It never asks about active recordings.
- The **Processing Gate** is the existing recording/schedule rule (`CLEANUP_GATE` and settling). It decides when cleanup work may proceed. Approving capacity never disables the Processing Gate, recording safety, the disk floor or reboot handoff.
- For ultra-parallel, the initial light settling interval is required before recovery mutation, stale scratch sweep or new admission. When the gate closes, no new group is admitted; the bounded admitted cohort may finish its current safe work, then a fresh uninterrupted light interval is required before admitting more.

### Busy hardware and unsupported groups

- Another program can use the same GPU after measurement. A recognized busy result closes fresh grants in that adapter or shared domain (or all video if scope is unknown). Healthy children finish, unrelated domains and non-encoding finishing continue, and after a 10-second cooldown one counted trial may run at a reduced ceiling. On success that lower ceiling stays for this invocation; repeat failure or lost binding parks that domain. A busy device is not a damaged Clip and never causes a software fallback or silent adapter swap.
- A group whose exact routine is uncovered (for example an unmeasured Day Box, repair route or backend) stays unfinished with its Originals in place while independent compatible groups can finish. A copy-only group needs no encoder permit after run authorization.
- If no permitted route completes a group, the run ends with code `1` and keeps its Originals; already published groups and their durable records stand.

### Pending disposal

If final-name proof and the day-note record succeeded but recycling an Original or folder was blocked, the output stays at its final name and the summary says **published; disposal pending**. Do not delete or rebuild that final file. A later run can retry only the still-authorized disposal after fresh proof; if the held file changed, it is not recycled.

### Return to the old modes

Remove `--ultra-parallel` to return to ordinary cleanup. The old modes remain as before:

- ordinary cleanup: `daily_cleanup.py DAY_FOLDER` (no review, no capacity profile);
- hardware-only: `daily_cleanup.py --hardware-only DAY_FOLDER`, optionally with `--encoder NAME` or `--check --hardware-only`;
- manual merge recovery: `daily_cleanup.py --merge-leftovers DAY_FOLDER`;
- ultra-parallel merge recovery: `daily_cleanup.py --ultra-parallel --process --merge-leftovers DAY_FOLDER`.

`--ultra-parallel` refuses to combine with `--hardware-only`, `--check`, `--check-cleanup` or `--encoder` (exit `2`). `--merge-leftovers` is accepted only with `--process`. Automatic cleanup never measures, approves or enters this mode. No flag writes a saved enable switch.

### Safety of the run itself

Eligible groups from the whole Day Folder enter one bounded queue. Each group is worked in private scratch inside the Day Folder, joined in source order, with safe staged proof, moved to its final name, proved again under the recording guard, recorded in the day note, and only then are authorized Originals recycled. A short group can finish and publish while a longer unrelated group is still working. The live evidence below records the effective limits actually approved and the actual peak number of simultaneous encodes, separately from measured capacity. Help prints examples before probing; argument errors end before probing or touching a Day Folder.

## 2. Live verification record

Results were produced on this Windows machine with the real public command, generated disposable Clips and real GPU targets. Values below are filled from the reproducible run recorded in the companion JSON. See section 4 for items that remain unverified.

### 2.1 Environment observed (from the final scripted run)

- Run window (UTC): `2026-12-28T12:07:09Z` to `2026-12-28T12:15:20Z`; script `tools/verify_19_gpu_and_flow.py`; Python `3.12.10 (MSC v.1943 64 bit)`; OS `Windows-11-10.0.26200-SP0` (Windows build `10.0.26200`); host id `HZK-PC`.
- FFmpeg: `C:\Users\user\AppData\Local\Microsoft\WinGet\Packages\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe\ffmpeg-9.0-full_build\bin\ffmpeg.EXE`
  - `ffmpeg version 9.0-full_build-www.gyan.dev Copyright (c) 2000-2026 the FFmpeg developers`, `built with gcc 16.1.0 (Rev2, Built by MSYS2 project)`.
  - Recorded tool identity: `ffmpeg`, version `ffmpeg version 9.0-full_build-www.gyan.dev`, executable SHA-256 `05f4251bce9293c2ab492cb17ca7724a0ffd0d06c881ba2ee83b82a89c2fc740`.
- Physical adapters and measured wide targets:
  - **AMF**: AMD RadeonT 660M, `PCI\VEN_1002&DEV_1681&SUBSYS_3AF817AA&REV_C9\4&23FBA460&0&0041`, adapter key `pci-2e034031d045ffd945ca7fe71707aa6bb79d012508174221ed0064519f0bc2db`, driver id `{4d36e968-e325-11ce-bfc1-08002be10318}\0001`, driver version `32.0.21045.35002`, DXGI selector `0`, no CUDA selector, backend AMF, binding `d3d11va dx:0`, target `pci-2e.../hevc_amf/wide`, recipe digest `94fb5ba0f7181319743a9122e5543141f99d9aabd80e0f72162342a14bb72623`.
  - **NVENC**: NVIDIA GeForce RTX 3050 Laptop GPU, `PCI\VEN_10DE&DEV_25A2&SUBSYS_3AF817AA&REV_A1\4&916989F&0&0009`, adapter key `pci-68a45cf1fe2ba4bd6c37c8fa6a86bf76b5db5c920fa7c6e3ff7eb74a975288bd`, driver id `{4d36e968-e325-11ce-bfc1-08002be10318}\0000`, driver version `32.0.16.1062`, DXGI selector `1`, CUDA selector `0`, backend NVENC, binding `-gpu 0`, target `pci-68a.../hevc_nvenc/wide`, recipe digest `eb673511b025e00bce4c800e835a48080556202bcc9ccb2d984e10765933a3f7`.
- Inventory (`daily_cleanup.py --ultra-parallel`, exit `0`, `1.344 s`): 2 physical adapters and 12 candidate target keys; skipped `Microsoft Basic Render Driver` (software renderer), the display-only AMD alias `ROOT\DISPLAY\0000` (already counted once), QSV (no Intel adapter found, not tried), Media Foundation/Vulkan/VAAPI (outside this build, no proved binding). Inventory printed `Identification only - no cleanup started` and `Measured capacity: not measured`.
- Historical fixture for this record: `ffmpeg-lavfi-gradients-testsrc2-v2`, version `2`, seed `20261228`, 6000 pictures at 30 pictures/s (200 s), 48000 Hz stereo sound, variants wide 960x540, portrait 540x960, square 960x540. The current measurement fixture is a 30-second burst clip (900 pictures) and one `--trial` entry automatically covers wide, portrait and square recipes, with average proved parallelism shown in the report. Fixture uses deterministic seeded explicit-colour gradients composed with moving testsrc2 detail and bitexact encoding.
- Disposable overrides: `LOCALAPPDATA`, `TEMP` and the recording-exclusion control store pointed into `C:\Users\user\AppData\Local\Temp\opencode\verify19-gpu-52596-d63cdc26`; `CLEANUP_GATE=off`, `CLEANUP_GATE_SETTLE_SECONDS=0` only for these disposable runs. Default gate behavior was not changed. Disposable roots were under `C:\ProgramData` and were removed after each run; the scratch folder was removed (`scratch_removed: true`).

### 2.2 Deterministic command validation (separate from live GPU)

The script ran 14 public-command cases without hardware probing or profile writes; all **passed**: help examples before probing (`--ultra-parallel --help`, exit `0`, no adapter probe); incompatible `--hardware-only` and `--check-cleanup` (exit `2`); `--merge-leftovers` without `--process` refused (exit `2`); new-mode flag without `--ultra-parallel`; mutually exclusive actions; Day Folder refused for review; `--process` without Day Folder; malformed profile name, trial count and review ID; missing profile review and approval holds (exit `1`); and `--process` without approval refusing before any Day Folder check (exit `1`). None of these non-processing/refused commands created local profile data.

Separately, focused deterministic pytest suites (live hardware off) passed: see section 5.

### 2.3 Case 1 — two simultaneous encodes of the same target on one physical adapter

**Measurement command (exact):**

```powershell
.\.venv\Scripts\python.exe daily_cleanup.py --ultra-parallel --measure-capacity --capacity-profile t12-pair --trial "pci-2e034031d045ffd945ca7fe71707aa6bb79d012508174221ed0064519f0bc2db/hevc_amf/wide=2"
```

- Exit `0`; elapsed `194.797 s`. One baseline row and one joint row `AMD hevc_amf/wide x2`, two clean repeats; recommendation kept the smallest 1-slot proposal (`normalized_score 0.9906`) and recorded the larger passing choice `x2` (`normalized_score 0.997`); this is not a claim of a machine maximum or speedup.
- **Positive binding and genuine picture progress** (all four children bound to `d3d11va dx:0`, both workers of each repeat):

| Repeat | Worker PIDs | Binding passed | Common picture-progress window | Positive one-second picture intervals (both) | Window pictures | Decoded pictures | Sound proof |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `141544`, `128384` | true, true | `1000–26797 ms` (`25797 ms`) | `26`, `26` | `5890`, `5898` | `6000`, `6000` | true, true |
| 2 | `108928`, `14616` | true, true | `1000–26782 ms` (`25782 ms`) | `26`, `26` | `5891`, `5896` | `6000`, `6000` | true, true |

Both workers independently decoded to all 6000 expected pictures with non-silent sound; overlap is from picture-progress samples, not worker lifetimes.

**Edit, review, approval, processing (exact flow):**

- The script edited only `requested` in `policy.json`: `total_slots` `1 -> 2`, AMD `adapter_slots` `1 -> 2`, `hevc_amf/wide` `target_slots` `1 -> 2` (within the passed `x2` vector; the old approval did not exist). Read-only review returned exit `1` pending with review ID `95b986d7479b0718f493e691bd754da7b24ea514c4d51bd272dea1211d4d8077`; explicit approval for that exact ID returned exit `0` (`0.625 s`). No Day Folder was checked by measurement, review or approval.
- Process command: `daily_cleanup.py --ultra-parallel --process --capacity-profile t12-pair "C:\ProgramData\OpenCode 19-12 pair-dab82207\verify 12-pair-Clips-20260105"` on a freshly enrolled disposable root. Exit `0`; elapsed `31.796 s`; disposable root removed afterwards (`disposable_root_removed: true`).
- **Effective approved limits** (snapshot): total `2`, AMD adapter `2`, `hevc_amf/wide` target `2`. **Actual peak simultaneous video encodes:** `2` (`hevc_amf: 2`, AMD adapter: `2`) at relative `12.281 s`, within every effective limit. Same-target overlaps observed: **3** (`0.562 s`, `4.641 s`, `0.781 s`).
- Encode intervals from the application encode log (relative seconds from process start; external 20 ms process monitor corroborated the same four jobs):
  - `Ben_20260105_100500.mp4` `[12.281, 12.843]` (`hevc_amf`)
  - `Ava_20260105_100000.mp4` `[12.281, 17.484]` (`hevc_amf`)
  - `Ava_20260105_100000.mp4` `[12.843, 18.265]` (`hevc_amf`)
  - `Ava_20260105_100000.mp4` `[17.484, 21.125]` (`hevc_amf`)
- **Early publication while another group was unfinished:** Cara final name first seen at `12.140 s` (copy-only, no encode job), Ben final name at `13.593 s`, Ava final name at `27.625 s`. Ben published while Ava's last encode did not end until `21.125 s` and Ava stayed unfinished until `27.625 s`. No predecessor barrier blocked Ben or Cara.
- **Staged and final-name proof:** 3 owned staging scratch directories and 10 staged files observed during the run; no staging scratch remained at the end; final names appeared only after their own last encode ended; 0 Original Person Folders remained; day top level contained only the three final files, `cleanup-day.txt` and `cleanup-promotion.json` (`{"records":[],"version":2}`). Note recorded `PROMOTED` passed-every-check lines for Cara, Ben, Ava, `MERGED ... from 3 Clips, 120.0 seconds`, `recycled=5...complete=yes...promoted=3`.
- **Independent output proofs:**

| Final file | Video | Day Box | Sound | Duration | Decoded pictures | Sound proof | Source-order samples (s) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `Ava_20260105_100000.mp4` | H.265 (`hevc`) | 1280x720 | AAC 48000 Hz stereo | `120.0 s` | `3600` | decode clean, max volume `-0.5 dB` | 20 red `[239,49,29]`, 60 green `[19,166,25]`, 100 blue `[27,42,230]` |
| `Ben_20260105_100500.mp4` | H.265 (`hevc`) | 1280x720 | AAC 48000 Hz stereo | `2.0 s` | `60` | decode clean, max volume `-0.6 dB` | 1 yellow `[226,183,23]` |
| `Cara_20260105_100600.mp4` | H.264 (`h264`, copied untouched) | 1280x720 | AAC 48000 Hz stereo | `3.0 s` | `90` | decode clean, max volume `-0.6 dB` | 1.5 white `[223,223,223]` |

### 2.4 Case 2 — joint overlap across two physical adapters under one jointly measured and approved plan

**Measurement command (exact):**

```powershell
.\.venv\Scripts\python.exe daily_cleanup.py --ultra-parallel --measure-capacity --capacity-profile t12-joint --trial "pci-2e034031d045ffd945ca7fe71707aa6bb79d012508174221ed0064519f0bc2db/hevc_amf/wide=1" --trial "pci-68a45cf1fe2ba4bd6c37c8fa6a86bf76b5db5c920fa7c6e3ff7eb74a975288bd/hevc_nvenc/wide=1"
```

- Exit `0`; elapsed `216.515 s`. Baselines for both targets and joint row `{AMD hevc_amf/wide: 1, NVENC hevc_nvenc/wide: 1}` passed two clean repeats; recommendation is exactly that joint 2-slot vector (`normalized_score 1.7239`), not a sum of independent maxima.
- **Positive binding and genuine picture progress:**

| Repeat | AMF worker (PID, selector, binding) | NVENC worker (PID, selector, binding) | Common picture-progress window | Positive intervals (AMF / NVENC) | Window pictures (AMF / NVENC) | Decoded pictures (both) | Sound proof (both) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `136004`, `d3d11va dx:0`, true | `44696`, `-gpu 0`, true | `1000–18000 ms` (`17000 ms`) | `13` / `17` | `5803` / `5578` | `6000`, `6000` | true, true |
| 2 | `41736`, `d3d11va dx:0`, true | `64328`, `-gpu 0`, true | `1000–18000 ms` (`17000 ms`) | `13` / `17` | `5803` / `5581` | `6000`, `6000` | true, true |

**Edit, review, approval, processing (exact flow):**

- The script wrote the same valid joint request back to `policy.json` and ran read-only review (exit `1` pending, review ID `785839eb13c2b4853328adbbe3946008fd87f4428e791e5bb5f7912f4be29945`), then explicit approval (exit `0`, `0.625 s`).
- Process command ran in a disposable root whose path contains spaces and an apostrophe: `C:\ProgramData\OpenCode 19-12 O'Brien-e18946dd\verify 12-joint-Clips-20260105`. Exit `0`; elapsed `32.828 s`; disposable root removed afterwards.
- **Effective approved limits:** total `2`, AMD adapter `1`, NVENC adapter `1`, `hevc_amf/wide` target `1`, `hevc_nvenc/wide` target `1`. **Actual peak simultaneous video encodes:** `2` (`hevc_amf: 1`, `hevc_nvenc: 1`, AMD adapter `1`, NVENC adapter `1`) at relative `12.031 s`, within every effective limit.
- **Cross-adapter overlap observed:** **1** pair, `0.469 s`: AMF Ben `[12.031, 12.500]` overlapped NVENC Ava `[12.031, 16.125]`. All four encode intervals (application log; external process monitor corroborated):
  - `Ben_20260105_100500.mp4` `[12.031, 12.500]` (`hevc_amf`, AMD RadeonT 660M)
  - `Ava_20260105_100000.mp4` `[12.031, 16.125]` (`hevc_nvenc`, NVIDIA RTX 3050)
  - `Ava_20260105_100000.mp4` `[16.141, 20.172]` (`hevc_nvenc`, NVIDIA RTX 3050)
  - `Ava_20260105_100000.mp4` `[20.172, 24.203]` (`hevc_nvenc`, NVIDIA RTX 3050)
- Two groups latched different adapters (Ben copied to AMF, Ava encoded on NVENC); the copy-only Cara group finished without an encoder job; Ava's clips stayed on one adapter and were joined in source order.
- **Early publication:** Cara final first seen at `12.047 s`, Ben at `13.125 s`, Ava at `29.406 s`. Ben published while Ava's last encode ended at `24.203 s` and Ava remained unfinished until `29.406 s`.
- **Staged/final proof and note:** 3 owned staging scratch dirs, 10 staged files observed, none remained; final names appeared after each group's last encode; no Original Person Folder remained; day note recorded `FIXED` for Ben/Cara, `MERGED ... from 3 Clips, 120.0 seconds` for Ava, `PROMOTED` passed-every-check for all three, `recycled=5 ... complete=yes ... promoted=3`.
- **Independent output proofs:**

| Final file | Video | Day Box | Sound | Duration | Decoded pictures | Sound proof | Source-order samples (s) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `Ava_20260105_100000.mp4` | H.265 (`hevc`) | 1280x720 | AAC 48000 Hz stereo | `120.0 s` | `3600` | decode clean, max volume `-0.5 dB` | 20 red `[223,30,32]`, 60 green `[30,190,30]`, 100 blue `[30,31,222]` |
| `Ben_20260105_100500.mp4` | H.265 (`hevc`) | 1280x720 | AAC 48000 Hz stereo | `2.0 s` | `60` | decode clean, max volume `-0.6 dB` | 1 yellow `[226,183,23]` |
| `Cara_20260105_100600.mp4` | H.264 (`h264`, copied untouched) | 1280x720 | AAC 48000 Hz stereo | `3.0 s` | `90` | decode clean, max volume `-0.6 dB` | 1.5 white `[223,223,223]` |

All live checks above are **real hardware encodes**; no software video encoder ran in the verified flow (fixtures were generated with `libx264` as disposable inputs, and fixtures are outside the day). The external process monitor had 20 ms sampling jitter at child handoff; exact peaks and overlaps above use the application encode log with matching monotonic times, corroborated by the monitor.

### 2.5 Verified / failed / unverified target and Box cases (live vs deterministic)

| Target / Box / case | Live result on this machine |
| --- | --- |
| AMD `hevc_amf/wide`, two simultaneous encodes on one adapter (measurement + process) | **verified passed** (section 2.3) |
| NVIDIA `hevc_nvenc/wide`, two simultaneous encodes on one adapter | **verified in exploratory live run during this ticket** (all four children bound, ~36 s overlapping picture progress over two repeats, 6000 decoded pictures and sound proof each); the final reproducible script selects the first sorted adapter AMD for its pair case. |
| AMD `hevc_amf/wide` + NVIDIA `hevc_nvenc/wide` joint plan (measurement + process) | **verified passed** (section 2.4) |
| Single baselines for both wide H.265 targets (`hevc_amf/wide`, `hevc_nvenc/wide`) | **verified passed** (measurement baseline rows) |
| Copy-only wide H.264 (`1280x720` source) | **verified passed** in both process runs (Cara, no encoder job) |
| Space and apostrophe in disposable Day Folder path with ultra process/join | **verified passed** in section 2.4 run |
| AMD or NVIDIA `portrait` / `square` recipes | **unverified** (not measured in this live record; deterministic tests only) |
| NVIDIA `h264_nvenc` or AMD `h264_amf` targets | **unverified** as live capacity targets (deterministic paths only; no separate live measurement here) |
| Intel QSV any Box | **unverified** (no supported physical Intel adapter on this machine) |
| Identical-model physical GPU pair | **unverified** (only one NVIDIA and one AMD physical adapter here) |
| Media Foundation / Vulkan / VAAPI backends | **unverified / out of scope** (outside this build; no proved binding) |
| Live final-run failures | **none** after fixes below; exploratory defects that failed before fixes are recorded in section 3. |

## 3. Defects found during live verification and fixed

All five defects were found by real live or end-to-end runs, fixed in the shipped code with focused regression tests in `tests/test_ticket_12_live_and_guide.py`, and then rechecked with a fresh live run.

1. **Capacity fixture generator failed live (`core/capacity_measurement.py`).** The old fixture command passed `:seed=` to FFmpeg 9.0's `testsrc2` filter, which has no such option. The first live measurement held before any encode with `Fixture preparation did not complete: fixture generation failed ... Option not found ... testsrc2=...:seed=...`. Fixed `build_fixture_command` to compose a seeded, explicit-colour moving `gradients` source with `testsrc2` through `blend`, bump generator identity/version to `ffmpeg-lavfi-gradients-testsrc2-v2` / `2`, and keep bitexact encoding. Test: `test_fixture_command_uses_deterministic_supported_filters`.
2. **Concurrent measurement children shared one diagnostic buffer (`core/capacity_measurement.py`).** In `WindowsBenchmarkBackend.run_repeat`, the output-drain thread captured the loop variable `buffer` by closure late binding, so when two children ran together both wrote into the last child's buffer. The first child's log was truncated/missing its `GPU #0 - <...>` binding line even though it exited 0 with 6000 pictures, and the pair trial falsely failed with `explicit adapter binding was not proved`. Fixed by passing each child's own buffer as a drain argument. Test: `test_run_repeat_keeps_each_child_diagnostic_separate` (asserts unique child markers stay separate and both bind).
3. **All groups latched the same adapter under a joint multi-adapter plan (`core/ultra_process.py`).** Live joint processing before the fix sent every encode to the first sorted adapter (AMD) and left the approved NVENC slot idle; no cross-adapter overlap happened even though the approved plan had 1 + 1 capacity. Target selection only looked at active grants, not at targets already latched by other groups that had surveyed but not yet started encoding. Fixed by tracking one target assignment per group on `UltraRunBoundary`, counting other groups' latches across total/adapter/target/shared/runtime headroom, spreading new groups across available adapters, updating latches on a forced whole-group replacement, and releasing copy-only/settled groups' latches after sealing so they do not block encoders. Tests: `test_two_groups_latch_different_adapters_under_joint_plan`, `test_same_target_pair_plan_still_allows_two_groups_on_that_target`; live section 2.4 confirms cross-adapter overlap and peak 1 + 1.
4. **Processing command did not configure the normal rotating cleanup log (`core/ultra_process.py`).** Because every ultra action was routed before logging setup, a real `--process` run produced no `cleanup.log` and no per-person log trail even though it processed media. Fixed `run_process` to configure the ordinary log only after the capacity snapshot identification gate passes; inventory, measure, review and approval stay console-only and still write no log. Test: `test_process_configures_logging_after_snapshot_not_on_snapshot_failure`.
5. **Measured evidence recorded an empty driver version (`core/capacity_measurement.py`).** On this Windows machine the device instance's `DriverVersion` value is absent; the installed version lives under the class key named by the instance's `Driver` value. Evidence stored `driver_version: ""`, so a driver update keeping the same class instance `Driver` id would not invalidate stale evidence. Fixed `_windows_driver_fields` to fall back to `SYSTEM\CurrentControlSet\Control\Class\<Driver>\DriverVersion`. Test: `test_driver_version_falls_back_to_class_key`; final live evidence records `32.0.21045.35002` (AMD) and `32.0.16.1062` (NVIDIA).

During verification-script development, the script itself was also corrected to (a) drain the public process output to files while monitoring so a logging console pipe cannot deadlock, (b) classify yellow/white test colours correctly, and (c) compute exact encode peaks/overlaps from the application encode log instead of 20 ms process-poll jitter; these are verification harness fixes, not shipped cleanup behavior.

## 4. Unverified, not performed, and scope limits

- **Intel QSV hardware**: no supported physical Intel adapter is present on this machine. All QSV cases are **unverified**, not passed.
- **Identical-model physical GPU pairs**: this machine has one NVIDIA adapter and one AMD adapter; no two same-model physical adapters exist to test. **Unverified**.
- **Day Box recipes beyond the measured `wide` H.265 targets**: the live runs measured and processed wide targets (`hevc_nvenc/wide`, `hevc_amf/wide`). Portrait and square recipes are covered only by deterministic tests unless separately measured later; a real day needing an uncovered box stays unfinished.
- **Vendor encoder telemetry**: `encoder_telemetry` is `null` with a recorded reason on this host; no per-engine attribution or vendor session count is claimed. Overlap evidence comes from each child's binding diagnostic, one-second monotonic picture progress samples and independent decode/sound proofs.
- **Universal speedup or count**: the measured vectors mean "at least this vector passed under these tested conditions" for the generated fixture, not a machine maximum, a vendor slot count, or whole-day throughput. No speedup promise is made.
- **Real production roots and recordings**: not used and intentionally not enrolled. Disposable roots were created under `C:\ProgramData` because the user profile temp path is published by Windows share `user` and enrollment correctly refuses shared roots. Disposable Originals recycled by the real run go to the Windows recycle bin outside the script's removal scope; disposable final files and roots are removed by the script unless `--keep` is used.
- **Real Windows reboot**: not performed; controlled reboot/handoff behavior is covered by the writer-safety record `docs/verification/19-live-windows-writer-safety.md` (hard process death simulation only).
- **Old single-job or separate-adapter evidence as joint proof**: not counted. Only the joint measurement and process runs in this record prove the multi-adapter overlap, and the pair runs prove two simultaneous encodes of the same target on one adapter.

## 5. How to rerun

Live-capable verification script (disposable root and temp profile; writes JSON evidence; exit `0` when deterministic checks pass and live cases pass or are honestly unverified, `1` on failure):

```powershell
.\.venv\Scripts\python.exe tools\verify_19_gpu_and_flow.py --json docs\verification\19-live-gpu-and-operator-guide.json
```

Deterministic-only smoke run (no hardware or media needed; live cases reported unverified):

```powershell
.\.venv\Scripts\python.exe tools\verify_19_gpu_and_flow.py --deterministic-only
```

Focused deterministic tests (run separately):

```powershell
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider tests\test_ticket_12_live_and_guide.py tests\test_ultra_parallel.py tests\test_ultra_process.py tests\test_ultra_staging.py tests\test_ultra_contention.py tests\test_capacity_measurement.py tests\test_capacity_review.py tests\test_ticket_10_day_wide.py
```
