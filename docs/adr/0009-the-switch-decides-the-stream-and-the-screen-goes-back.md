# The Broadcast Switch decides the outgoing stream, and the screen goes back on the way out

Two gaps showed up once the automator owned both a recorder and a broadcast:

1. The recorder kept pulling `RECORD_STREAM_URL` down while broadcasting was off. On the target machine that address is the same stream site the broadcast would send to, so with the switch off there is no outgoing stream at all — the address answers nothing, ffmpeg retries forever, and the log fills with a fault that cannot clear. Worse, the two jobs have no meaning together: recording this screen's *own* outgoing stream while sending it out is the same pictures twice.
2. The screen fix enforces one Rotation and one Resolution, and nothing put the user's own arrangement back. The machine stayed portrait at the broadcast size after the automator stopped, so the next person at the keyboard met a sideways screen and had to fix it by hand.

We decided:

**The Broadcast Switch answers first, for the automator's own recording.** With `BROADCAST_ENABLED` off there is no outgoing stream, so `_should_record` answers "no" whatever the Recording Mode says, and the disk guard is not even read. With the switch on, the Recording Mode decides exactly as before (`off`, `long-living`, `follow-schedule`). The startup line says so in one sentence instead of naming an empty address or a missing recorder program as a fault, because with the switch off neither is one.

**The List Recorder is not touched by this.** It records one **Listed Person's** stream — somebody else's pictures pulled down from the network — not this screen's broadcast. So it keeps running whatever the switch says, and the per-person recordings in the person's folder go on.

**With the switch off, OBS is stopped and closed.** A stream left running by an earlier run would keep sending this screen out for hours, so the first check that finds one stops it. OBS is then closed, because a stream site must not be fed by a program nobody started and nobody is watching. Both happen once, not once per cycle: an OBS the user opens by hand later is left alone.

**The way out closes OBS.** Ctrl+C, and the end of a rehearsal, stop the stream and close OBS. Mid-run the automator leaves OBS open and idle when an Allowed Period ends, because the next period is minutes away. The way out is different: nothing is coming back, so nothing is left running.

**The screen is read once at launch and put back on the way out.** Right after the DPI and the startup lines, before the first monitor cycle can run the screen fix, the current Rotation and size are read once. On the way out — after the List Recorder, the recording, and the stream — the launch arrangement comes back: turn to Rotation 0, set the launch size there, turn to the launch Rotation last. Same order and same two-attempt, read-back rule as the fix, and for the same reason (ADR-0003): the size tool refuses to work on a sideways screen. A screen that already matches is never touched, so a run that changed nothing produces no flicker at all. The rehearsal restores it too, because the rehearsal runs the screen fix for real.

## Considered Options

- **Let the recording mode alone decide, and fail loudly when the address is dead** — rejected: a fault that cannot clear, every reconnection, for as long as the switch is off. The address is not wrong; there is simply nothing there.
- **Record the incoming stream while broadcasting** — rejected: it is the same screen twice, once on disk and once on the air, at double the disk and CPU cost, for a file nobody asked for.
- **Make the switch also stop the List Recorder** — rejected: a person's stream is not this screen's broadcast, and stopping their recordings for a broadcasting setting would surprise anybody reading the two blocks of settings side by side.
- **Leave OBS alone with the switch off, as before** — rejected: it leaves a stream nobody asked for sending the screen out, which is exactly the failure the switch exists to prevent.
- **Close OBS when an Allowed Period ends** — rejected: the next period may start minutes later, and reopening OBS costs the delay ADR-0006 already refused to pay.
- **Return the screen to a fixed pair from settings** — rejected: the user's own arrangement is what they had before the automator started, and a second setting would be a second thing to keep right. The reading at launch is what "before" means.
- **Restore the size without touching the Rotation** — rejected: the size tool refuses to apply a size on a sideways screen, so the size would silently stay wrong on a portrait machine.
- **Restore on every period end** — rejected: Suspend is a pause, not an end. The user's screen comes back when the automator's run ends, which is the moment they asked for their machine back.

## Consequences

- The switch off now means: no outgoing stream, nothing recorded from `RECORD_STREAM_URL`, OBS stopped and closed once, the List Recorder untouched.
- The switch on means: the broadcast follows the Schedule, and the Recording Mode records the outgoing stream exactly as before.
- One more line at launch, naming the launch Rotation and size. It appears after the Clips folder line and before the Broadcast Switch line, so a reader sees what will be put back before reading what will change it.
- Every way out pays for the restore: up to two turns plus one size call, four turns and two size calls in the worst case. Nothing is touched when the screen already matches.
- A screen that cannot be read at launch is one warning, and nothing is restored: the automator never guesses an arrangement.
- `--check-obs` still reads nothing and restores nothing; it touches no screen, no rotation, and no OBS process.
- A future reader may think the launch reading belongs inside the screen fix. It does not: the fix runs inside the first cycle, and by then the screen may already be changed.
