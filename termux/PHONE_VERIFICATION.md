# Termux phone verification checklist

Status: **PARTIALLY VERIFIED on 2026-12-20** on the authorized Termux phone over SSH using generated media only. Default and keep runs, Unicode and spaces, mixed and rotated pictures, absent/empty/corrupt audio, missing FFprobe, malformed settings, occupied target refusal, retrieval, competing runs, Ctrl+C, killed-parent lock inheritance (separate live-child lease check), low space and permission failures passed. These checks found and fixed source-timing, empty-sound, corrupt-sound and installer line-ending defects. Still covered only by automated tests: a true no-header-duration fixture (FFmpeg 9.1 still reported a duration for the generated fragmented file) and interruption exactly between publication and Original moves. The exact-username spelling cases added later are covered by automated tests on Windows only; their on-device check is pending. Recheck any item changed later.

Use **generated media only**. Do not run cleanup, decode, export, or view the confidential samples. Do not use a live recording folder. Keep generated scratch under a fresh private folder and remove it when finished.

The existing automated Windows tests already cover the engine logic; this checklist proves the real phone environment: native Termux, real storage, real media tools, real process control and real cancellation.

## Preparation on the phone

1. Install packages and the allowlisted cleanup:

```sh
pkg update
pkg install python ffmpeg
cd /path/to/project-checkout
sh termux/install.sh
python "$HOME/tg-ui-automation/daily_cleanup.py" --help
```

2. Make a disposable generated-media workspace and confirm tools:

```sh
python --version
ffmpeg -version | head -n 1
ffprobe -version | head -n 1
WORK="$HOME/tg-ui-automation-phone-check"
rm -rf "$WORK"
mkdir -m 700 "$WORK" "$HOME/tg-ui-automation-staging"
test -d "$HOME/tg-ui-automation-staging"
```

3. Confirm private staging is not shared storage:

```sh
realpath "$HOME/tg-ui-automation-staging"
realpath "$HOME/storage/shared" || true
```

Expected: staging resolves under the app-private home, not `/storage`, `/sdcard`, or `~/storage`.

## A. Clean-sheet checks

- [ ] Default settings path absent gives defaults; malformed JSON or an unknown key exits `2` and names the key.
- [ ] `--check` with no folder exits `0` with real tools, says `Folder storage: not checked`, says index rebuild is disabled/limited, and writes no log.
- [ ] `--check "$STAGED_DAY"` runs real storage probes, changes no pre-existing file or sentinel, and writes no persistent log.
- [ ] Missing FFprobe (temporarily point settings to an FFmpeg-only folder or rename FFprobe in a copy) makes readiness exit `1`, names the missing tool, and a real run changes nothing.
- [ ] Low-space or unwritable staging refuses clearly; no Original moves or verdict marks appear.
- [ ] Wrong-platform refusal example: `python "$HOME/tg-ui-automation/main.py" --help` prints `This command only runs on Windows. On Termux, only manual Daily Cleanup is supported.` to stderr and exits `1`; it creates no log or settings. If `record_streams.py`, `move_old_recordings.py`, `sort_legacy_participant_recordings.py`, or `ffmpeg_cmd.ps1` are present in the checkout copy, they refuse the same way before work.

## B. Generate fixtures

Create generated clips with the following helper (run inside `sh`):

```sh
mkclip() {
  out="$1"; size="$2"; seconds="${3:-0.6}"; kind="${4:-av}"
  mkdir -p "$(dirname "$out")"
  vf="testsrc2=s=$size:r=30:d=$seconds"
  af="sine=frequency=440:sample_rate=48000:duration=$seconds"
  if [ "$kind" = "noaudio" ]; then
    ffmpeg -hide_banner -nostdin -v error -y -f lavfi -i "$vf" \
      -c:v libx264 -preset ultrafast -profile:v high -pix_fmt yuv420p -an "$out"
  elif [ "$kind" = "videoonly" ]; then
    ffmpeg -hide_banner -nostdin -v error -y -f lavfi -i "$vf" \
      -c:v libx264 -preset ultrafast -profile:v high -pix_fmt yuv420p -an "$out"
  elif [ "$kind" = "black" ]; then
    ffmpeg -hide_banner -nostdin -v error -y \
      -f lavfi -i "color=c=black:s=$size:r=30:d=$seconds" \
      -f lavfi -i "anullsrc=r=48000:cl=stereo:d=$seconds" \
      -c:v libx264 -preset ultrafast -profile:v high -pix_fmt yuv420p \
      -c:a aac -b:a 192k "$out"
  else
    ffmpeg -hide_banner -nostdin -v error -y -f lavfi -i "$vf" -f lavfi -i "$af" \
      -c:v libx264 -preset ultrafast -profile:v high -pix_fmt yuv420p \
      -c:a aac -b:a 192k "$out"
  fi
}
```

Generate the positive day (spaces and Unicode), mixed shapes, rotated clips, and sound cases:

```sh
DAY_A="$HOME/tg-ui-automation-staging/Day Folder Ünïcode 20260105-20260105"
mkdir -p "$DAY_A/Alice" "$DAY_A/Bob" "$DAY_A/增加"
mkclip "$DAY_A/Alice/Alice_20260105_010203.mp4" 1280x720 0.6 av
mkclip "$DAY_A/Alice/Alice_20260105_010304.mp4" 1280x720 0.6 av
mkclip "$DAY_A/Bob/Bob_20260105_020000.mp4" 720x1280 0.6 av
mkclip "$DAY_A/增加/增加_20260105_030000.mp4" 1280x1280 0.6 av

# Rotated generated clips: verify ffprobe reports 90 and 270 display rotation.
mkclip "$WORK/plain.mp4" 320x180 0.6 av
ffmpeg -hide_banner -nostdin -v error -y -display_rotation 90 -i "$WORK/plain.mp4" -c copy "$WORK/rot90.mp4"
ffmpeg -hide_banner -nostdin -v error -y -display_rotation 270 -i "$WORK/plain.mp4" -c copy "$WORK/rot270.mp4"
ffprobe -v error -show_entries stream_side_data=rotation -of default=nw=1 "$WORK/rot90.mp4"
ffprobe -v error -show_entries stream_side_data=rotation -of default=nw=1 "$WORK/rot270.mp4"

# Absent audio stream.
mkclip "$WORK/absent-audio.mp4" 640x360 0.4 videoonly

# Corrupt AAC packet: overwrite one middle audio packet with 0xFF bytes (generated fixture only).
mkclip "$WORK/corrupt-audio.mp4" 640x360 0.6 av
python - "$WORK/corrupt-audio.mp4" <<'PY'
import json, subprocess, sys
from pathlib import Path
path = sys.argv[1]
p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0",
    "-show_entries", "packet=pos,size", "-of", "json", path],
    capture_output=True, text=True, check=True)
packets = json.loads(p.stdout)["packets"]
middle = packets[len(packets) // 2]
pos = int(middle["pos"])
size = int(middle["size"])
data = bytearray(Path(path).read_bytes())
for i in range(pos, min(len(data), pos + size)):
    data[i] = 0xFF
Path(path).write_bytes(data)
PY

# Present-but-empty audio stream: keep the audio stream, zero its sample table.
mkclip "$WORK/empty-audio.mp4" 640x360 0.6 av
python - "$WORK/empty-audio.mp4" <<'PY'
import struct, sys
from pathlib import Path
path = sys.argv[1]
data = bytearray(Path(path).read_bytes())
positions = []
index = 0
while True:
    found = data.find(b"stsz", index)
    if found < 0:
        break
    positions.append(found)
    index = found + 1
assert len(positions) >= 2, "need separate video and audio sample tables"
stsz = positions[-1]
struct.pack_into(">I", data, stsz + 8, 0)
struct.pack_into(">I", data, stsz + 12, 0)
Path(path).write_bytes(data)
PY
ffprobe -v error -select_streams a:0 -show_entries stream=codec_type -of csv=p=0 "$WORK/empty-audio.mp4"

# Missing header duration: fragmented synthetic MP4. Confirm ffprobe reports N/A or empty duration.
ffmpeg -hide_banner -nostdin -v error -y \
  -f lavfi -i "testsrc2=s=320x180:r=30:d=0.4" \
  -f lavfi -i "sine=frequency=440:sample_rate=48000:duration=0.4" \
  -c:v libx264 -preset medium -crf 23 -profile:v high -pix_fmt yuv420p \
  -c:a aac -b:a 192k -movflags empty_moov+frag_keyframe "$WORK/no-header-duration.mp4"
ffprobe -v error -show_entries format=duration -of default=nw=1 "$WORK/no-header-duration.mp4"
```

- [ ] Generated fixtures are synthetic; no confidential sample was opened, decoded, exported, or viewed.

## C. Required phone scenarios

Run each scenario on a fresh disposable Day Folder under private staging. Record pass/fail and any exact output line.

- [ ] **Default cleanup run** (`CLEANUP_ORIGINALS` default `move-to-recovery`) on a generated healthy multi-person day with spaces and Unicode path: exits `0`, writes verified Day Files at the top of the Day Folder, writes `cleanup-day.txt`, reports move to private recovery, and leaves no Originals in the Person Folders. Check `.cleanup-recovery/<token>/` holds Originals at recorded relative paths and `receipt.json`.
- [ ] **Keep-mode run** (`{"CLEANUP_ORIGINALS":"keep"}` in `~/.config/tg-ui-automation/cleanup.json`): exits `0`, verified Day Files and note appear, every Original and Person Folder stays in place, and the report says keep was intentional.
- [ ] **Mixed and rotated output**: run mixed wide/portrait/square and rotated 90°/270° generated inputs; verify the Day Box follows displayed orientation, grouped joins keep expected picture count and sound end, and no image scratch/thumbnails are left or written.
- [ ] **Absent audio** generated clip is filled with silence; **present-but-empty audio** generated clip is filled with silence; **corrupt AAC** is reported as corrupt/unfinished and not silently accepted merely because the tool printed progress.
- [ ] **Missing header duration** generated fragmented MP4 is measured by stream/packet evidence; it is not automatically called empty, lost, or verified by the missing header alone.
- [ ] **No-replacement behavior**: occupy a target name and run; both files remain unaltered and the run refuses/reports unfinished without replacing anything. Also test real retrieval copy refusing an occupied destination.
- [ ] **Competing invocations**: start one cleanup on a generated day and start a second on the same folder (try both the exact path and a path alias to the same folder); the second exits `1` busy immediately without changing day contents. Confirm a stale lock name alone does not make a finished job look busy.
- [ ] **Ctrl+C during media work**: interrupt a generated encode; owned FFmpeg child stops, no unverified output is promoted, exit `1`, and a rerun can safely finish.
- [ ] **Killed-parent child exclusion**: kill the parent process outright while a generated long encode child still holds the folder; a new cleanup on the same Day Folder must remain busy and must not sweep or move while that old child can still write. After the old child ends, a new run can recover safely.
- [ ] **Interruption and retry**: interrupt between publication and Original moves, then rerun the same folder and same note without deleting the note or verified output; it finishes pending moves once without duplicate marks or replacement. Also retry an already complete day and confirm it is safe and cheap.
- [ ] **Actual Original retrieval**: copy a recovery Original to a fresh private separate folder and verify identical bytes, recovery copy still present, and destination refused if occupied. Use the guide's `mkdir` and `test ! -e` steps; no restore command replaces files.
- [ ] **Space/storage failures**: if tested on the phone, verify low free space refuses before touching contents and permission failure leaves unfinished work without an `EMPTY` or `LOST` verdict.

## D. Release decision

- [ ] All phone items above executed on the authorized Termux device with generated media.
- [ ] Any unverified item or failure is listed explicitly as unverified/failed in the release report.
- [ ] Windows manual, automatic-child, gate, cleanup preflight, encoding, timing, and recovery regressions are green separately.

Phone release validation is **owed** until this checklist is completed on the device.
