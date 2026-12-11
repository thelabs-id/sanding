# Measurements for the R1 release gate

The R1 gate ([ROADMAP.md](ROADMAP.md)) asks for NFR-01 to NFR-04 to be benchmarked, and the thresholds agreed with the owner, before the pilot. The console's **Measurements** page shows each target, the current figure for the last 7 or 30 days, and one of three states: *Meets target*, *Misses target* or *Not enough data*. The same figures are printed by:

```sh
docker compose exec api python -m sanding.cli report <owner> [--days 30]
```

Every figure comes from records Sanding keeps itself. Each section below says what the figure covers and what it does not. The targets are the provisional values in [REQUIREMENTS.md](../REQUIREMENTS.md) until the owner agrees them.

## NFR-01 Voice responsiveness

**Target:** p95 ≤ 5 s from the end of the owner's sentence to the first substantive audible reply, on the real device, in each language.

On the factory route the vendor runs the conversation, so Sanding cannot time turns itself. The owner times them by hand and logs each one under **Log a voice trial**: the language, the seconds, whether the reply was correct and in the right language, and an optional short note. No transcript is stored.

How to time a trial:
1. Film the robot with a phone, close enough to hear it.
2. Ask a question that needs a real answer, such as the weather or "What are my reminders?".
3. In the video, measure from the last syllable you spoke to the first word of the answer. A chime, a face change or "hmm" does not count.
4. Log it. Use normal conditions: home Wi-Fi, the robot at its usual place.

The page shows p50 and p95 per language with the nearest-rank method. It reads *Not enough data* until each language has 20 trials, and *Misses target* as soon as a language with 20 trials has a p95 above 5 s. Remove a trial logged by mistake from the list.

## NFR-02 Reminder dispatch

**Target:** at least 95% of due occurrences recorded within 60 s while the VPS scheduler and database are available.

Each occurrence stores when it was due (`scheduled_at`) and when the worker recorded it (`recorded_at`). The delay is the difference. Two kinds of occurrence are left out of the share and counted separately:
- **Due while the server was down:** the due minute is missing from the uptime samples, or the occurrence was caught up late across a down minute. These count against availability (NFR-03) instead.
- **Created already overdue:** due before the reminder existed, so recorded on creation.

This measures the server recording the reminder in the console. Speaking it on the device, playback and acknowledgment are not measured on the factory route, where the robot speaks only when asked.

## NFR-03 Availability

**Target:** 99% monthly.

On every tick the worker probes the API's `/readyz` over the internal network (`SANDING_API_PROBE_URL`) and writes one row per minute to `uptime_minutes`. A failed probe marks its minute failed. A minute with **no row** means the worker, the database or the whole VPS was down. Counting starts at the first sample, so the time before this version was deployed is not counted as downtime. The minute in progress is not counted either. Rows older than 400 days are deleted.

Not covered:
- **Public reachability:** DNS, TLS and Caddy. An outside uptime monitor on `https://<host>/healthz` covers that, and its choice is the owner's.
- **After a restore:** the samples since the backup was taken are lost. That period shows as downtime, so note restores when reviewing the figure.

Deploys count as downtime for the seconds the containers restart.

## NFR-04 Recovery

**Target (proposed):** RPO 24 h, RTO 4 h.

`infrastructure/backup/sanding-restore-drill.sh` restores the newest encrypted backup into a throwaway database. It records the result in Sanding (audit action `ops.restore_drill`) through `python -m sanding.cli record-drill`:
- pass or fail; a drill that stops on a checksum mismatch or a restore error counts as failed;
- the seconds the drill took;
- the backup's age, from the time in its file name.

The page reads *Meets target* when the last drill passed within 4 h on a backup at most 24 h old. It reads *Misses target* when the drill failed, took longer, or used an older backup, and *Not enough data* when the backup's age could not be read.

The drill measures restoring the data only. A real recovery adds provisioning the VPS, the steps in [DEPLOYMENT.md](DEPLOYMENT.md#backup-and-restore), and the owner setting new credentials. Time a full recovery at least once before the pilot and record it in the pilot notes.

Drills need the backup key and an offsite copy. Until those exist, this target reads *Not enough data*.
