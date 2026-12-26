# 18 Cleanup hardware encoding live verification record

Status: live two-adapter verification passed on Windows 11 with generated media in disposable temp Day Folders. No real user files were used. The recorded fixture paths are disposable paths under the temp folder.

## Machine and recording tool

- FFmpeg: `C:\Users\user\AppData\Local\Microsoft\WinGet\Packages\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe\ffmpeg-9.0-full_build\bin\ffmpeg.EXE`; ffmpeg version 9.0-full_build-www.gyan.dev Copyright (c) 2000-2026 the FFmpeg developers
- Python: 3.12.10 (tags/v3.12.10:0cc8128, Apr  8 2025, 12:21:36) [MSC v.1943 64 bit (AMD64)]
- Physical adapters proved and used:
  - AMD RadeonT 660M - PCI bus 6, device 0, function 0, identity `PCI\VEN_1002&DEV_1681&SUBSYS_3AF817AA&REV_C9\4&23FBA460&0&0041`; backend AMF, encoder `hevc_amf`, binding `d3d11va dx:0`, init `['-init_hw_device', 'd3d11va=dx:0']`, recipe video args `['-c:v', 'hevc_amf', '-quality', 'high_quality', '-rc', 'vbr_peak', '-b:v', '800k', '-maxrate', '1000k', '-bufsize', '2000k', '-profile:v', 'main']`
  - AMD RadeonT 660M - PCI bus 6, device 0, function 0, identity `PCI\VEN_1002&DEV_1681&SUBSYS_3AF817AA&REV_C9\4&23FBA460&0&0041`; backend AMF, encoder `h264_amf`, binding `d3d11va dx:0`, init `['-init_hw_device', 'd3d11va=dx:0']`, recipe video args `['-c:v', 'h264_amf', '-quality', 'high_quality', '-rc', 'vbr_peak', '-b:v', '800k', '-maxrate', '1000k', '-bufsize', '2000k', '-profile:v', 'high']`
  - NVIDIA GeForce RTX 3050 Laptop GPU - PCI bus 1, device 0, function 0, identity `PCI\VEN_10DE&DEV_25A2&SUBSYS_3AF817AA&REV_A1\4&916989F&0&0009`; backend NVENC, encoder `hevc_nvenc`, binding `-gpu 0`, init `[]`, recipe video args `['-c:v', 'hevc_nvenc', '-preset', 'p7', '-tune', 'hq', '-rc', 'vbr', '-cq', '23', '-b:v', '0', '-maxrate', '1000k', '-bufsize', '2000k', '-profile:v', 'main', '-spatial-aq', '1', '-gpu', '0']`
  - NVIDIA GeForce RTX 3050 Laptop GPU - PCI bus 1, device 0, function 0, identity `PCI\VEN_10DE&DEV_25A2&SUBSYS_3AF817AA&REV_A1\4&916989F&0&0009`; backend NVENC, encoder `h264_nvenc`, binding `-gpu 0`, init `[]`, recipe video args `['-c:v', 'h264_nvenc', '-preset', 'p7', '-tune', 'hq', '-rc', 'vbr', '-cq', '23', '-b:v', '0', '-maxrate', '1000k', '-bufsize', '2000k', '-profile:v', 'high', '-spatial-aq', '1', '-gpu', '0']`
- Windows video controllers / drivers:
  - Parsec Virtual Display Adapter: vendor Parsec Cloud, Inc., driver 0.45.0.0 (/Date(1706140800000)/), PNP `ROOT\DISPLAY\0000`
  - AMD RadeonT 660M: vendor Advanced Micro Devices, Inc., driver 32.0.21045.35002 (/Date(1796860800000)/), PNP `PCI\VEN_1002&DEV_1681&SUBSYS_3AF817AA&REV_C9\4&23FBA460&0&0041`
  - NVIDIA GeForce RTX 3050 Laptop GPU: vendor NVIDIA, driver 32.0.16.1062 (/Date(1781136000000)/), PNP `PCI\VEN_10DE&DEV_25A2&SUBSYS_3AF817AA&REV_A1\4&916989F&0&0009`

Test-only overrides for the live runs: `CLEANUP_GATE=off`, `CLEANUP_GATE_SETTLE_SECONDS=0`. Disk constraints stayed at defaults; all media was generated with FFmpeg (`color` + `sine`, H.264/AAC, 30 fps, 640x480 unless noted).

## Readiness and pin behavior

```text
2026-12-27 00:01:49,980 [INFO] Readiness check; nothing will be changed.

2026-12-27 00:01:49,980 [INFO] Mode: hardware-only. Video encoding must use one proved hardware target; software video encoders are not allowed.

2026-12-27 00:01:49,980 [INFO] Hardware eligible: AMD RadeonT 660M via AMF, PCI bus 6, device 0, function 0: hevc_amf, h264_amf; NVIDIA GeForce RTX 3050 Laptop GPU via NVENC, PCI bus 1, device 0, function 0: hevc_nvenc, h264_nvenc

2026-12-27 00:01:49,980 [INFO] Hardware proved: AMD RadeonT 660M via AMF, PCI bus 6, device 0, function 0: hevc_amf, h264_amf; NVIDIA GeForce RTX 3050 Laptop GPU via NVENC, PCI bus 1, device 0, function 0: hevc_nvenc, h264_nvenc

2026-12-27 00:01:49,981 [INFO] Hardware excluded: DXGI adapter 2 (AMD RadeonT 660M): virtual or non-PCI adapter (ROOT\DISPLAY\0000), not a physical GPU; DXGI adapter 3 (Microsoft Basic Render Driver): software renderer, not a physical GPU; QSV encoders: no supported physical adapter from that vendor was found; not tried; Media Foundation encoders: outside this build: no proved adapter binding; Vulkan encoders: outside this build: no proved adapter binding; VAAPI encoders: outside this build: no proved adapter binding

2026-12-27 00:01:49,981 [INFO] Recording tool: ready. the recording tool 'ffmpeg' is ready for hardware-only encoding, using hevc_amf on AMD RadeonT 660M (AMF, d3d11va dx:0).

2026-12-27 00:01:49,981 [INFO] Index rebuild tool: ready. It rebuilt a test Clip from its test reference.

2026-12-27 00:01:49,981 [INFO] Recycle helper: ready. Originals go to the recycle bin.

2026-12-27 00:01:49,981 [INFO] Write access: not checked, because no Day Folder was given. Pass the Day Folder as well to check writing.

2026-12-27 00:01:49,981 [INFO] Ready to clean.
```

- `--check-cleanup --hardware-only` (no folder): exit `0`; `--check` and `--check-cleanup` aliases work with and without a folder.
- `--hardware-only --encoder libx264` (CPU pin): exit `2` before any probe or work.
- `--hardware-only --encoder not_an_encoder`: exit `2` before any probe or work.
- `--hardware-only --encoder hevc_qsv` (recognized hardware pin, no usable Intel device): exit `1`, nothing changed.

## Live two-adapter runs

### Ordinary joins (two groups, two clips each)

- Command: `daily_cleanup.py --hardware-only C:\Users\user\AppData\Local\Temp\opencode\verify18\ordinary18-Clips-20260105` (Windows CLI, real day command)
- Exit code: `0`; wall time `2026-12-26T23:56:39` to `2026-12-26T23:58:04`
- Hardware encode intervals logged: 4
- Selected target per group (one target only per group):
  - **Alice**: AMD RadeonT 660M - `hevc_amf` via AMF (`d3d11va dx:0`), PCI `PCI\VEN_1002&DEV_1681&SUBSYS_3AF817AA&REV_C9\4&23FBA460&0&0041`
  - **Bob**: NVIDIA GeForce RTX 3050 Laptop GPU - `hevc_nvenc` via NVENC (`-gpu 0`), PCI `PCI\VEN_10DE&DEV_25A2&SUBSYS_3AF817AA&REV_A1\4&916989F&0&0009`
- Cross-adapter overlapping encode intervals: **2**
  - Alice AMD RadeonT 660M `hevc_amf` [176671.578, 176674.000] overlaps Bob NVIDIA GeForce RTX 3050 Laptop GPU `hevc_nvenc` [176672.296, 176674.812] by 1.704 s (monotonic seconds)
  - Alice AMD RadeonT 660M `hevc_amf` [176681.281, 176683.718] overlaps Bob NVIDIA GeForce RTX 3050 Laptop GPU `hevc_nvenc` [176682.000, 176684.593] by 1.718 s (monotonic seconds)
- Observed `ffmpeg -c:v` values during the run (readiness probes included): `h264_amf, h264_nvenc, hevc_amf, hevc_nvenc, png`; no `libx264`/`libx265` video encode appeared.
- Staged temp artifacts observed before publication: 8; final names observed at top: Alice_20260105_230000.mp4, Bob_20260105_230100.mp4
- Day note outcome:
```text
MERGED    Alice_20260105_230000.mp4  from 2 Clips, 7.0 seconds
MERGED    Bob_20260105_230100.mp4  from 2 Clips, 7.0 seconds
PROMOTED  Alice_20260105_230000.mp4  Alice: the day file passed every check, so it is now at the top of the day folder "ordinary18-Clips-20260105" and her folder is in the recycle bin.
PROMOTED  Bob_20260105_230100.mp4  Bob: the day file passed every check, so it is now at the top of the day folder "ordinary18-Clips-20260105" and her folder is in the recycle bin.
SUMMARY   day=2026-01-05 people=2 fixed=0 merged=2 recycled=4 skipped=0 screen-clips=0 complete=yes healed=0 missing=0 lost=0 promoted=2
SUMMARY   People:         2 (all finished)
SUMMARY   Files fixed:    0
SUMMARY   Files merged:   2
SUMMARY   Files recycled: 4
SUMMARY   Files skipped:  0
SUMMARY   Picture:        Alice - wide frame 1280x720, picture H.265
SUMMARY   Picture:        Bob - wide frame 1280x720, picture H.265
SUMMARY   Group:          Alice - new result (Alice_20260105_230000.mp4)
SUMMARY   Group:          Bob - new result (Bob_20260105_230100.mp4)
SUMMARY   Folders recycled: 2
SUMMARY   Day complete:   yes
COMPLETE  2026-12-26T23:58:04
```
- Independent read-back after publication:
  - `Alice_20260105_230000.mp4`: aac 48000Hz 2ch, hevc 1280x720 30/1, duration 7.000000 s, video decode rc=0, audio decode rc=0
  - `Bob_20260105_230100.mp4`: aac 48000Hz 2ch, hevc 1280x720 30/1, duration 7.000000 s, video decode rc=0, audio decode rc=0

### Forced nested joins (two groups, 21 clips each; 20-clip merge-group cap forces group files then a day join)

- Command: `daily_cleanup.py --hardware-only C:\Users\user\AppData\Local\Temp\opencode\verify18\nested18-Clips-20260105` (Windows CLI, real day command)
- Exit code: `0`; wall time `2026-12-26T23:58:25` to `2026-12-26T23:59:17`
- Hardware encode intervals logged: 42
- Selected target per group (one target only per group):
  - **Alice**: AMD RadeonT 660M - `hevc_amf` via AMF (`d3d11va dx:0`), PCI `PCI\VEN_1002&DEV_1681&SUBSYS_3AF817AA&REV_C9\4&23FBA460&0&0041`
  - **Bob**: NVIDIA GeForce RTX 3050 Laptop GPU - `hevc_nvenc` via NVENC (`-gpu 0`), PCI `PCI\VEN_10DE&DEV_25A2&SUBSYS_3AF817AA&REV_A1\4&916989F&0&0009`
- Cross-adapter overlapping encode intervals: **18**
  - Alice AMD RadeonT 660M `hevc_amf` [176758.578, 176758.906] overlaps Bob NVIDIA GeForce RTX 3050 Laptop GPU `hevc_nvenc` [176758.625, 176759.109] by 0.281 s (monotonic seconds)
  - Alice AMD RadeonT 660M `hevc_amf` [176759.406, 176759.734] overlaps Bob NVIDIA GeForce RTX 3050 Laptop GPU `hevc_nvenc` [176759.609, 176760.078] by 0.125 s (monotonic seconds)
  - Bob NVIDIA GeForce RTX 3050 Laptop GPU `hevc_nvenc` [176760.609, 176761.093] overlaps Alice AMD RadeonT 660M `hevc_amf` [176761.046, 176761.390] by 0.047 s (monotonic seconds)
  - Bob NVIDIA GeForce RTX 3050 Laptop GPU `hevc_nvenc` [176761.593, 176762.062] overlaps Alice AMD RadeonT 660M `hevc_amf` [176761.859, 176762.187] by 0.203 s (monotonic seconds)
  - Alice AMD RadeonT 660M `hevc_amf` [176762.671, 176763.015] overlaps Bob NVIDIA GeForce RTX 3050 Laptop GPU `hevc_nvenc` [176762.593, 176763.031] by 0.344 s (monotonic seconds)
  - Alice AMD RadeonT 660M `hevc_amf` [176763.515, 176763.843] overlaps Bob NVIDIA GeForce RTX 3050 Laptop GPU `hevc_nvenc` [176763.546, 176763.984] by 0.297 s (monotonic seconds)
  - Alice AMD RadeonT 660M `hevc_amf` [176764.328, 176764.671] overlaps Bob NVIDIA GeForce RTX 3050 Laptop GPU `hevc_nvenc` [176764.500, 176764.984] by 0.171 s (monotonic seconds)
  - Alice AMD RadeonT 660M `hevc_amf` [176765.171, 176765.531] overlaps Bob NVIDIA GeForce RTX 3050 Laptop GPU `hevc_nvenc` [176765.515, 176766.000] by 0.016 s (monotonic seconds)
  - Bob NVIDIA GeForce RTX 3050 Laptop GPU `hevc_nvenc` [176766.718, 176767.218] overlaps Alice AMD RadeonT 660M `hevc_amf` [176767.031, 176767.390] by 0.187 s (monotonic seconds)
  - Bob NVIDIA GeForce RTX 3050 Laptop GPU `hevc_nvenc` [176767.734, 176768.203] overlaps Alice AMD RadeonT 660M `hevc_amf` [176767.890, 176768.234] by 0.313 s (monotonic seconds)
  - ... 8 more overlaps in the JSON record
- Observed `ffmpeg -c:v` values during the run (readiness probes included): `h264_amf, h264_nvenc, hevc_amf, hevc_nvenc, png`; no `libx264`/`libx265` video encode appeared.
- Staged temp artifacts observed before publication: 54; final names observed at top: Alice_20260105_210000.mp4, Bob_20260105_220000.mp4
- Day note outcome:
```text
MERGED    Alice_20260105_210000.mp4  from 21 Clips, 21.0 seconds
MERGED    Bob_20260105_220000.mp4  from 21 Clips, 21.0 seconds
PROMOTED  Alice_20260105_210000.mp4  Alice: the day file passed every check, so it is now at the top of the day folder "nested18-Clips-20260105" and her folder is in the recycle bin.
PROMOTED  Bob_20260105_220000.mp4  Bob: the day file passed every check, so it is now at the top of the day folder "nested18-Clips-20260105" and her folder is in the recycle bin.
SUMMARY   day=2026-01-05 people=2 fixed=0 merged=2 recycled=42 skipped=0 screen-clips=0 complete=yes healed=0 missing=0 lost=0 promoted=2
SUMMARY   People:         2 (all finished)
SUMMARY   Files fixed:    0
SUMMARY   Files merged:   2
SUMMARY   Files recycled: 42
SUMMARY   Files skipped:  0
SUMMARY   Picture:        Alice - wide frame 1280x720, picture H.265
SUMMARY   Picture:        Bob - wide frame 1280x720, picture H.265
SUMMARY   Group:          Alice - new result (Alice_20260105_210000.mp4)
SUMMARY   Group:          Bob - new result (Bob_20260105_220000.mp4)
SUMMARY   Folders recycled: 2
SUMMARY   Day complete:   yes
COMPLETE  2026-12-26T23:59:17
```
- Independent read-back after publication:
  - `Alice_20260105_210000.mp4`: aac 48000Hz 2ch, hevc 1280x720 30/1, duration 21.000000 s, video decode rc=0, audio decode rc=0
  - `Bob_20260105_220000.mp4`: aac 48000Hz 2ch, hevc 1280x720 30/1, duration 21.000000 s, video decode rc=0, audio decode rc=0

### Copy-only day (picture already at the Day Box)

- Command: `daily_cleanup.py --hardware-only C:\Users\user\AppData\Local\Temp\opencode\verify18\copyonly18-Clips-20260105`; exit `0`; wall `2026-12-26T23:53:42` to `2026-12-26T23:54:19`
- Hardware encode intervals: **0** (readiness still proved both adapters; no video encode needed because the picture was copied untouched).
- Observed `ffmpeg -c:v` values: copy, h264_amf, h264_nvenc, hevc_amf, hevc_nvenc, png
- Note outcome:
```text
FIXED     Cara_20260105_220000.mp4  single-clip, 3.0 seconds
PROMOTED  Cara_20260105_220000.mp4  Cara: the day file passed every check, so it is now at the top of the day folder "copyonly18-Clips-20260105" and her folder is in the recycle bin.
SUMMARY   day=2026-01-05 people=1 fixed=1 merged=0 recycled=1 skipped=0 screen-clips=0 complete=yes healed=0 missing=0 lost=0 promoted=1
SUMMARY   People:         1 (all finished)
SUMMARY   Files fixed:    1
SUMMARY   Files merged:   0
SUMMARY   Files recycled: 1
SUMMARY   Files skipped:  0
SUMMARY   Picture:        Cara - wide frame 1280x720, picture H.264 (the recorder's own, copied untouched)
SUMMARY   Group:          Cara - new result (Cara_20260105_220000.mp4)
SUMMARY   Folders recycled: 1
SUMMARY   Day complete:   yes
COMPLETE  2026-12-26T23:54:18
```

### Ordinary no-option comparison

- Command: `daily_cleanup.py C:\Users\user\AppData\Local\Temp\opencode\verify18\compare18-Clips-20260105`; exit `0`; wall `2026-12-26T23:54:22` to `2026-12-26T23:55:37`
- Observed video codecs: `hevc_nvenc, png`. Ordinary mode chose its H.265 rung and processed groups one at a time, with the same published order, proofs, day note and summary outcome as the hardware-only runs.
- Log key lines:
```text
2026-12-26 23:54:25,615 [INFO] Video encoding uses H.265 on the NVIDIA encoder (hevc_nvenc).
2026-12-26 23:55:05,662 [INFO] Carol: 2 Clips became one Merged Clip 'Carol_20260105_230000.mp4' of 7.0 seconds.
2026-12-26 23:55:35,495 [INFO] Dave: 2 Clips became one Merged Clip 'Dave_20260105_230100.mp4' of 7.0 seconds.
2026-12-26 23:55:36,204 [INFO] Carol: the day file passed every check, so it is now at the top of the day folder "compare18-Clips-20260105" and her folder is in the recycle bin.
2026-12-26 23:55:36,215 [INFO] Dave: the day file passed every check, so it is now at the top of the day folder "compare18-Clips-20260105" and her folder is in the recycle bin.
2026-12-26 23:55:37,704 [INFO]   Files fixed:    0
2026-12-26 23:55:37,705 [INFO]   Files merged:   2
2026-12-26 23:55:37,705 [INFO]   Files recycled: 4
2026-12-26 23:55:37,707 [INFO]   Day complete:   yes
2026-12-26 23:55:37,707 [INFO] Day complete:   yes.
```
- Read-back proofs:
  - `Carol_20260105_230000.mp4`: aac 48000Hz 2ch, hevc 1280x720 30/1, duration 7.000000 s, video decode rc=0, audio decode rc=0
  - `Dave_20260105_230100.mp4`: aac 48000Hz 2ch, hevc 1280x720 30/1, duration 7.000000 s, video decode rc=0, audio decode rc=0

### Already completed groups are not rebuilt

- Hardware-only rerun of the ordinary two-adapter day: exit `0`, hardware encode intervals **0**, staged temp paths **0**, whole-folder snapshot (sizes, mtimes, hashes) unchanged: **True**.
- Earlier mixed 2+21 clip day rerun after completion: hardware-only exit `0`, encodes 0, snapshot unchanged True; ordinary rerun exit `0`, encodes 0, snapshot unchanged True.

### Note outcomes and authorized disposition with a test recycler substitute

The public cleanup entry point was run in-process with the recycle hook replaced by a test recycler that moved disposed paths into a temp bin folder instead of the Windows recycle bin. No real user file was touched.
- Exit code `0`; hardware encode intervals logged 4.
- Recycle calls (6): Eve_20260105_230000.mp4, Eve_20260105_230500.mp4, Frank_20260105_230100.mp4, Frank_20260105_230600.mp4, Eve, Frank
- Bin contents: Eve/, Eve_20260105_230000.mp4, Eve_20260105_230500.mp4, Frank/, Frank_20260105_230100.mp4, Frank_20260105_230600.mp4
- Files remaining in the Day Folder: Eve_20260105_230000.mp4, Frank_20260105_230100.mp4, cleanup-day.txt, cleanup-promotion.json
- Note outcome:
```text
MERGED    Eve_20260105_230000.mp4  from 2 Clips, 5.0 seconds
RECYCLED  Eve/Eve_20260105_230000.mp4
RECYCLED  Eve/Eve_20260105_230500.mp4
MERGED    Frank_20260105_230100.mp4  from 2 Clips, 5.0 seconds
RECYCLED  Frank/Frank_20260105_230100.mp4
RECYCLED  Frank/Frank_20260105_230600.mp4
PROMOTED  Eve_20260105_230000.mp4  Eve: the day file passed every check, so it is now at the top of the day folder "recycler18-Clips-20260105" and her folder is in the recycle bin.
PROMOTED  Frank_20260105_230100.mp4  Frank: the day file passed every check, so it is now at the top of the day folder "recycler18-Clips-20260105" and her folder is in the recycle bin.
SUMMARY   day=2026-01-05 people=2 fixed=0 merged=2 recycled=4 skipped=0 screen-clips=0 complete=yes healed=0 missing=0 lost=0 promoted=2
SUMMARY   Day:            2026-01-05
SUMMARY   People:         2 (all finished)
SUMMARY   Files fixed:    0
SUMMARY   day=2026-01-05 people=2 fixed=0 merged=2 recycled=4 skipped=0 screen-clips=0 complete=yes healed=0 missing=0 lost=0 promoted=2
SUMMARY   Day complete:   yes
COMPLETE  2026-12-27T00:00:08
```
- Log lines showing final-name proof:
```text
2026-12-27 00:00:03,005 [INFO] Eve: hardware encode started on AMD RadeonT 660M [PCI\VEN_1002&DEV_1681&SUBSYS_3AF817AA&REV_C9\4&23FBA460&0&0041] via AMF (hevc_amf, d3d11va dx:0) for .daycleanup-tmp-1974a290-copy-01-.daycleanup-tmp-1974a290-Eve_20260105_230000.mp4 at 176833.781.
2026-12-27 00:00:03,060 [INFO] Frank: hardware encode started on NVIDIA GeForce RTX 3050 Laptop GPU [PCI\VEN_10DE&DEV_25A2&SUBSYS_3AF817AA&REV_A1\4&916989F&0&0009] via NVENC (hevc_nvenc, -gpu 0) for .daycleanup-tmp-2157a516-copy-01-.daycleanup-tmp-2157a516-Frank_20260105_230100.mp4 at 176833.828.
2026-12-27 00:00:03,615 [INFO] Eve: hardware encode ended on AMD RadeonT 660M [PCI\VEN_1002&DEV_1681&SUBSYS_3AF817AA&REV_C9\4&23FBA460&0&0041] via AMF (hevc_amf, d3d11va dx:0) for .daycleanup-tmp-1974a290-copy-01-.daycleanup-tmp-1974a290-Eve_20260105_230000.mp4 at 176834.390 (status 0, 0.61s).
2026-12-27 00:00:03,789 [INFO] Frank: hardware encode ended on NVIDIA GeForce RTX 3050 Laptop GPU [PCI\VEN_10DE&DEV_25A2&SUBSYS_3AF817AA&REV_A1\4&916989F&0&0009] via NVENC (hevc_nvenc, -gpu 0) for .daycleanup-tmp-2157a516-copy-01-.daycleanup-tmp-2157a516-Frank_20260105_230100.mp4 at 176834.562 (status 0, 0.73s).
2026-12-27 00:00:04,349 [INFO] Eve: hardware encode started on AMD RadeonT 660M [PCI\VEN_1002&DEV_1681&SUBSYS_3AF817AA&REV_C9\4&23FBA460&0&0041] via AMF (hevc_amf, d3d11va dx:0) for .daycleanup-tmp-1974a290-copy-02-.daycleanup-tmp-1974a290-Eve_20260105_230000.mp4 at 176835.125.
2026-12-27 00:00:04,607 [INFO] Frank: hardware encode started on NVIDIA GeForce RTX 3050 Laptop GPU [PCI\VEN_10DE&DEV_25A2&SUBSYS_3AF817AA&REV_A1\4&916989F&0&0009] via NVENC (hevc_nvenc, -gpu 0) for .daycleanup-tmp-2157a516-copy-02-.daycleanup-tmp-2157a516-Frank_20260105_230100.mp4 at 176835.375.
2026-12-27 00:00:04,869 [INFO] Eve: hardware encode ended on AMD RadeonT 660M [PCI\VEN_1002&DEV_1681&SUBSYS_3AF817AA&REV_C9\4&23FBA460&0&0041] via AMF (hevc_amf, d3d11va dx:0) for .daycleanup-tmp-1974a290-copy-02-.daycleanup-tmp-1974a290-Eve_20260105_230000.mp4 at 176835.640 (status 0, 0.52s).
2026-12-27 00:00:05,169 [INFO] Frank: hardware encode ended on NVIDIA GeForce RTX 3050 Laptop GPU [PCI\VEN_10DE&DEV_25A2&SUBSYS_3AF817AA&REV_A1\4&916989F&0&0009] via NVENC (hevc_nvenc, -gpu 0) for .daycleanup-tmp-2157a516-copy-02-.daycleanup-tmp-2157a516-Frank_20260105_230100.mp4 at 176835.937 (status 0, 0.56s).
2026-12-27 00:00:08,497 [INFO] Eve: the day file passed every check, so it is now at the top of the day folder "recycler18-Clips-20260105" and her folder is in the recycle bin.
2026-12-27 00:00:08,499 [INFO] Frank: the day file passed every check, so it is now at the top of the day folder "recycler18-Clips-20260105" and her folder is in the recycle bin.
```

## Unverified combinations (not covered by live tests)

- Intel QSV hardware encoding (no Intel physical GPU on this machine; hevc_qsv pin exits 1 as unavailable).
- Pairs of two identical-model physical GPUs (this machine has one AMD and one NVIDIA adapter).

## Evidence notes

- Every new video encode in the hardware-only live runs logged one proved hardware target; no libx264/libx265 video encoder appeared in the observed ffmpeg command lines (the h264_* codecs seen during readiness probes are hardware probes; png is an image helper, not video output).
- Per-group target sets contain exactly one adapter/encoder; never a mixed-target group.
- Staged temporary artifacts (.daycleanup-tmp...) were observed inside the workers' scratch before final names appeared at the top of the Day Folder, and the log recorded the final-name proof sentence before publication was recorded as complete.
- The machine-readable companion record is `docs/verification/18-cleanup-hardware-encoding-live.json`.
