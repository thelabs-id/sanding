# Measurements for the R1 release gate

The R1 gate ([ROADMAP.md](ROADMAP.md)) asks for NFR-01 to NFR-04 to be benchmarked, and the thresholds agreed with the owner, before the pilot. The console's **Measurements** page shows each target, the current figure for the last 7 or 30 days, and one of three states: *Meets target*, *Misses target* or *Not enough data*. The same figures are printed by:

```sh
docker compose exec api python -m sanding.cli report <owner> [--days 30]
```

Every figure comes from records Sanding keeps itself. Each section below says what the figure covers and what it does not. The owner confirmed these R1 pilot targets on 2026-12-12 ([REQUIREMENTS.md](../REQUIREMENTS.md), [ROADMAP.md](ROADMAP.md)).

## NFR-01 Voice responsiveness

**Target:** p95 ≤ 5 s from the end of the owner's sentence to the first substantive audible reply, on the real device, in each language.

On the factory route the vendor runs the conversation, so Sanding cannot time turns itself. The owner times them by hand and logs each one under **Log a voice trial**: the language, the reply time, whether the reply was correct and in the right language, optionally the activation-to-feedback time, and an optional short note. No transcript is stored.

How to time a trial:
1. Film the robot with a phone, close enough to hear it.
2. Ask a question that needs a real answer, such as the weather or "What are my reminders?".
3. In the video, measure from the last syllable you spoke to the first word of the answer. A chime, a face change or "hmm" does not count.
4. If no answer comes within about 20 seconds, log the trial as **No reply came**. Never skip it: a no-reply trial counts as slower than any answer, so more than 5% of them make the p95 fail.
5. Optionally, time **activation to local feedback**: from the end of the wake word to the robot's listening cue (sound or face). NFR-01 asks for this separately; it is reported per language but not graded.
6. Log it. Use normal conditions: home Wi-Fi, the robot at its usual place.

The page shows p50 and p95 per language with the nearest-rank method. It reads *Not enough data* until each language has 20 trials, and *Misses target* as soon as a language with 20 trials has a p95 above 5 s. Remove a trial logged by mistake from the list.

## NFR-02 Reminder dispatch

**Target:** at least 95% of due occurrences recorded within 60 s while the VPS scheduler and database are available.

Each occurrence stores when it was due (`scheduled_at`) and when the worker recorded it (`recorded_at`). The delay is the difference. An occurrence is judged only after the minute holding its 60-second deadline has closed, so the evidence for it is complete. A recording made within the deadline is on time, whatever happened afterwards.

A due time that is past its deadline but **still not recorded** counts as a miss. For a stuck repeating reminder, every due time it has missed inside the period counts, worked out with the same recurrence rules the scheduler uses, even when it got stuck years before the period began. A due time that is already recorded (for example after an edit moved the reminder back) counts once. If the due times ever cannot all be worked out, the figure is marked incomplete and the target cannot read *Meets target*. Cancelling or rescheduling a reminder after it has missed a due time keeps that miss: the missed times are saved at that moment, so cleaning up a stuck reminder cannot improve the figure. A reminder cancelled before its 60 seconds are up leaves nothing behind. A due time before the reminder's schedule took effect (a reminder created or edited with a start date in the past) was never owed and is not counted; the scheduler marks such a time as caught up when it records it, so a later edit cannot make it count. Recorded and outstanding occurrences are read in one database statement, so a scheduler tick in between cannot drop either.

Two kinds of occurrence are left out of the share and counted separately:
- **Due while the scheduler was down:** a minute between the due time and the 60-second deadline has no scheduler tick (see NFR-03). Only scheduler evidence counts here: a failing API check does not excuse a late reminder, and neither does downtime after the deadline.
- **Created already overdue:** due before the reminder existed, so recorded on creation.

This measures the server recording the reminder in the console. Speaking it on the device, playback and acknowledgment are not measured on the factory route, where the robot speaks only when asked.

## NFR-03 Availability

**Target:** 99% monthly.

Availability is counted in whole minutes, in `uptime_minutes`:
- Each scheduler tick (every 15 s) marks its minute **scheduler ran**.
- A separate thread in the worker checks the API's `/readyz` over the internal network (`SANDING_API_PROBE_URL`) every 20 s, one check at a time, and marks the minute the check *started* as passed or failed. One failed check marks its whole minute failed. A slow or hanging API delays only the checks, never the scheduler.

A minute is **up** only when the scheduler ran and the API check passed in it. Everything else is down: no scheduler tick (worker, database or VPS down), a failed check, or no check at all (for example when the probe is not configured, or a check is still hanging). Counting starts at the first sample, so the time before this version was deployed is not counted as downtime. The minute in progress is not counted. Rows older than 400 days are deleted.

The target is always graded on the last 30 days, whatever period the page shows. It can only read *Meets target* after 30 full days of samples. It reads *Misses target* as soon as the downtime in those days is more than 1% of a month (432 minutes), and *Not enough data* until then.

Not covered:
- **Public reachability:** DNS, TLS and Caddy. An outside uptime monitor on `https://<host>/healthz` covers that, and its choice is the owner's.
- **After a restore:** the samples since the backup was taken are lost. That period shows as downtime, so note restores when reviewing the figure.

Because the resolution is one minute, a restart shorter than the gap between samples may not show at all, while a single failed check charges its whole minute. Deploys usually cost one or two minutes.

## NFR-04 Recovery

**Target:** RPO 24 h, RTO 4 h.

`infrastructure/backup/sanding-restore-drill.sh` restores an encrypted backup (the newest local one, or a file you name) into a throwaway database. It records the result in Sanding (audit action `ops.restore_drill`) through `python -m sanding.cli record-drill`:
- pass or fail; a drill that stops on a checksum mismatch or a restore error counts as failed;
- the seconds the drill itself took, measured before cleanup;
- the backup's age in seconds, only from the UTC time in its file name (`sanding-YYYYmmddTHHMMSSZ.dump.age`). A renamed file or a time in the future gives an unknown age; a file's modification time is never used, because copying or downloading changes it;
- where the backup came from: **local** (the VPS backup folder) or **supplied** (any other path, such as a copy just downloaded from offsite).

If the result cannot be saved (the api container or database is down), the script says so, prints the exact `record-drill` command to run later, and exits with status 3 even when the restore passed. That command carries the time the drill finished (`--finished-at`), and the console orders drills by that time, so a result saved late never hides a newer drill. If the drill database cannot be removed afterwards, the script prints the command to remove it. After a passing import it exits with status 4; the pass stays recorded, because the restore itself succeeded. A failed drill keeps its own status.

The page grades the backup that was restored. It reads *Meets target* when the last drill passed within 4 h on a backup at most 24 h old (compared in seconds, so 24 h 2 min is a miss). It reads *Misses target* when the drill failed, took longer, or used an older backup, and *Not enough data* when the backup's age is unknown.

To show that recovery works without the VPS, download the newest copy from the offsite destination to a folder outside `/var/backups/sanding`, with its `.sha256` file, and run the drill on it. The drill then shows as a **supplied copy**. A drill on a local copy proves the backup restores, not that the offsite copy can be retrieved.

The drill measures restoring the data only. A real recovery adds provisioning the VPS, the steps in [DEPLOYMENT.md](DEPLOYMENT.md#backup-and-restore), and the owner setting new credentials. Time a full recovery at least once before the pilot and record it in the pilot notes.

Drills need the backup key and an offsite copy. Until those exist, this target reads *Not enough data*.
