"""Evidence for the R1 release gate: NFR-01 to NFR-04 (docs/MEASUREMENTS.md).

Targets are the provisional values in REQUIREMENTS.md; the owner agrees the final
thresholds before the pilot. Every figure is computed from records Sanding keeps
itself, and each one says what it does not cover.
"""

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import case, delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from .models import AuditEvent, Owner, Reminder, ReminderOccurrence, UptimeMinute, VoiceTrial

VOICE_TARGET_P95 = 5.0          # NFR-01: seconds, end of utterance to first substantive audible reply
DISPATCH_TARGET_SECONDS = 60    # NFR-02: recorded within 60 s ...
DISPATCH_TARGET_SHARE = 0.95    # ... for at least 95% of due occurrences
UPTIME_TARGET = 0.99            # NFR-03: monthly
RTO_HOURS, RPO_HOURS = 4, 24    # NFR-04 (proposed)
MIN_SAMPLES = 20                # below this a percentile or share is reported as "not enough data"
UPTIME_KEEP_DAYS = 400
DRILL = "ops.restore_drill"


def percentile(values: list[float], share: float) -> float | None:
    """Nearest-rank percentile: the smallest value with at least `share` of the values at or below it."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


def minute_of(moment: datetime) -> datetime:
    return moment.replace(second=0, microsecond=0)


# --- NFR-03: availability -------------------------------------------------------

def record_minute(session: Session, now: datetime, api_ok: bool | None) -> None:
    """Called by the worker on each tick. Within a minute, one failed API probe marks the minute failed."""
    stmt = insert(UptimeMinute).values(minute=minute_of(now), api_ok=api_ok)
    stmt = stmt.on_conflict_do_update(index_elements=["minute"], set_={"api_ok": case(
        (stmt.excluded.api_ok.is_(None), UptimeMinute.api_ok),
        (UptimeMinute.api_ok.is_(False), False),
        else_=stmt.excluded.api_ok)})
    session.execute(stmt)


def prune_minutes(session: Session, now: datetime) -> None:
    session.execute(delete(UptimeMinute).where(UptimeMinute.minute < now - timedelta(days=UPTIME_KEEP_DAYS)))


@dataclass
class Uptime:
    expected: int = 0               # whole minutes in the window since measuring began
    up: int = 0                     # minutes with a worker sample and no failed API probe
    no_sample: int = 0              # worker, database or VPS down
    api_failed: int = 0             # worker ran but the API probe failed
    since: datetime | None = None   # start of the measured window
    outages: list[tuple[datetime, int]] = field(default_factory=list)  # (start, minutes), newest first

    @property
    def share(self) -> float | None:
        return self.up / self.expected if self.expected else None


def uptime(session: Session, now: datetime, days: int) -> Uptime:
    end = minute_of(now)  # the current minute is still in progress and is not counted
    first = session.scalar(select(UptimeMinute.minute).order_by(UptimeMinute.minute).limit(1))
    if first is None:
        return Uptime()
    start = max(end - timedelta(days=days), first)
    rows = dict(session.execute(select(UptimeMinute.minute, UptimeMinute.api_ok)
                                .where(UptimeMinute.minute >= start, UptimeMinute.minute < end)).all())
    result = Uptime(since=start)
    run_start, run = None, 0
    moment = start
    while moment < end:
        result.expected += 1
        if moment not in rows:
            result.no_sample += 1
            down = True
        elif rows[moment] is False:
            result.api_failed += 1
            down = True
        else:
            result.up += 1
            down = False
        if down:
            run_start, run = (run_start or moment), run + 1
        elif run:
            result.outages.append((run_start, run))
            run_start, run = None, 0
        moment += timedelta(minutes=1)
    if run:
        result.outages.append((run_start, run))
    result.outages.reverse()
    return result


def downtime_minutes(session: Session, start: datetime, end: datetime) -> set[datetime]:
    """Minutes in [start, end) with no sample or a failed probe, within the measured period."""
    first = session.scalar(select(UptimeMinute.minute).order_by(UptimeMinute.minute).limit(1))
    if first is None:
        return set()
    rows = dict(session.execute(select(UptimeMinute.minute, UptimeMinute.api_ok)
                                .where(UptimeMinute.minute >= start, UptimeMinute.minute < end)).all())
    down, moment = set(), max(minute_of(start), first)
    while moment < end:
        if rows.get(moment, False) is False:
            down.add(moment)
        moment += timedelta(minutes=1)
    return down


# --- NFR-02: reminder dispatch ---------------------------------------------------

@dataclass
class Dispatch:
    counted: int = 0
    on_time: int = 0
    p95_seconds: float | None = None
    worst_seconds: float | None = None
    excluded_backdated: int = 0     # scheduled before the reminder existed: caught up on creation
    excluded_downtime: int = 0      # scheduled while the worker, database or VPS was down
    late: list[tuple[datetime, float]] = field(default_factory=list)  # (scheduled_at, seconds), worst first

    @property
    def share(self) -> float | None:
        return self.on_time / self.counted if self.counted else None


def dispatch(session: Session, owner: Owner, now: datetime, days: int) -> Dispatch:
    since = now - timedelta(days=days)
    rows = session.execute(
        select(ReminderOccurrence.scheduled_at, ReminderOccurrence.recorded_at, Reminder.created_at)
        .join(Reminder, Reminder.id == ReminderOccurrence.reminder_id)
        .where(ReminderOccurrence.owner_id == owner.id, ReminderOccurrence.scheduled_at >= since,
               ReminderOccurrence.scheduled_at < now)).all()
    down = downtime_minutes(session, since, now) if rows else set()
    result, delays = Dispatch(), []
    for scheduled, recorded, created in rows:
        if scheduled < created:
            result.excluded_backdated += 1
            continue
        delay = (recorded - scheduled).total_seconds()
        # The target holds "while the scheduler and database are available": an occurrence due in
        # a down minute, or caught up late after one, is reported separately rather than hidden.
        if minute_of(scheduled) in down or (delay > DISPATCH_TARGET_SECONDS and _down_between(down, scheduled, recorded)):
            result.excluded_downtime += 1
            continue
        result.counted += 1
        delays.append(delay)
        if delay <= DISPATCH_TARGET_SECONDS:
            result.on_time += 1
        else:
            result.late.append((scheduled, delay))
    result.p95_seconds = percentile(delays, 0.95)
    result.worst_seconds = max(delays) if delays else None
    result.late.sort(key=lambda item: -item[1])
    del result.late[10:]
    return result


def _down_between(down: set[datetime], start: datetime, end: datetime) -> bool:
    moment = minute_of(start)
    while moment <= end:
        if moment in down:
            return True
        moment += timedelta(minutes=1)
    return False


# --- NFR-01: voice responsiveness ------------------------------------------------

@dataclass
class Voice:
    language: str
    trials: int = 0
    p50: float | None = None
    p95: float | None = None
    replies_ok: int = 0


def add_trial(session: Session, owner: Owner, workspace_id, language: str, seconds: str, reply_ok: bool,
              note: str) -> VoiceTrial:
    if language not in ("en", "id"):
        raise ValueError("Choose English or Indonesian.")
    try:
        value = round(float(seconds.replace(",", ".")), 2)
    except ValueError:
        raise ValueError("Enter the time in seconds, for example 3.4.") from None
    if not 0 < value < 120:
        raise ValueError("The time must be more than 0 and under 120 seconds.")
    note = " ".join(note.split())
    if len(note) > 120:
        raise ValueError("Keep the note under 120 characters.")
    trial = VoiceTrial(owner_id=owner.id, workspace_id=workspace_id, language=language, seconds=value,
                       reply_ok=reply_ok, note=note)
    session.add(trial)
    session.flush()
    return trial


def delete_trial(session: Session, owner: Owner, trial_id) -> bool:
    return bool(session.execute(delete(VoiceTrial).where(VoiceTrial.id == trial_id, VoiceTrial.owner_id == owner.id)
                                .returning(VoiceTrial.id)).first())


def recent_trials(session: Session, owner: Owner, limit: int = 30) -> list[VoiceTrial]:
    return list(session.scalars(select(VoiceTrial).where(VoiceTrial.owner_id == owner.id)
                                .order_by(VoiceTrial.created_at.desc()).limit(limit)))


def voice(session: Session, owner: Owner, now: datetime, days: int) -> list[Voice]:
    rows = session.execute(select(VoiceTrial.language, VoiceTrial.seconds, VoiceTrial.reply_ok)
                           .where(VoiceTrial.owner_id == owner.id,
                                  VoiceTrial.created_at >= now - timedelta(days=days))).all()
    out = []
    for language in ("en", "id"):
        times = [s for lang, s, _ in rows if lang == language]
        out.append(Voice(language, len(times), percentile(times, 0.5), percentile(times, 0.95),
                         sum(1 for lang, _, ok in rows if lang == language and ok)))
    return out


# --- NFR-04: recovery -------------------------------------------------------------

def drills(session: Session, limit: int = 10) -> list[AuditEvent]:
    return list(session.scalars(select(AuditEvent).where(AuditEvent.action == DRILL)
                                .order_by(AuditEvent.at.desc()).limit(limit)))


def record_drill(session: Session, seconds: int, backup_age_hours: float | None, passed: bool) -> None:
    from .services import audit

    audit(session, actor="system", action=DRILL, outcome="ok" if passed else "failed", seconds=int(seconds),
          backup_age_hours=None if backup_age_hours is None else round(backup_age_hours, 1))


# --- Plain-text report (CLI) -------------------------------------------------------

def _pct(share: float | None) -> str:
    return "no data" if share is None else f"{share * 100:.2f}%"


def _secs(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f} s"


def report_text(session: Session, owner: Owner, days: int = 30, now: datetime | None = None) -> str:
    from .scheduling import utcnow

    now = now or utcnow()
    lines = [f"Sanding R1 measurements, last {days} days (targets are provisional)", ""]
    lines.append(f"NFR-01 voice, p95 <= {VOICE_TARGET_P95:.0f} s (hand-timed on the device):")
    for v in voice(session, owner, now, days):
        name = "English" if v.language == "en" else "Indonesian"
        enough = "" if v.trials >= MIN_SAMPLES else f"  [need {MIN_SAMPLES - v.trials} more trials]"
        lines.append(f"  {name}: {v.trials} trials, p50 {_secs(v.p50)}, p95 {_secs(v.p95)}, "
                     f"correct replies {v.replies_ok}/{v.trials}{enough}")
    d = dispatch(session, owner, now, days)
    lines += ["", f"NFR-02 reminders recorded within {DISPATCH_TARGET_SECONDS} s, target "
              f">= {DISPATCH_TARGET_SHARE:.0%}:",
              f"  {d.on_time}/{d.counted} on time ({_pct(d.share)}), p95 {_secs(d.p95_seconds)}, "
              f"worst {_secs(d.worst_seconds)}",
              f"  not counted: {d.excluded_downtime} due during measured downtime, "
              f"{d.excluded_backdated} backdated on creation"]
    u = uptime(session, now, days)
    lines += ["", f"NFR-03 availability, target {UPTIME_TARGET:.0%} monthly (worker samples and API probe):"]
    if u.since is None:
        lines.append("  no samples yet")
    else:
        lines.append(f"  {_pct(u.share)} of {u.expected} minutes since {u.since:%Y-%m-%d %H:%M} UTC; "
                     f"{u.no_sample} min without a sample, {u.api_failed} min API failing")
        for start, minutes in u.outages[:5]:
            lines.append(f"  outage {start:%Y-%m-%d %H:%M} UTC, {minutes} min")
    lines += ["", f"NFR-04 recovery, proposed RPO {RPO_HOURS} h, RTO {RTO_HOURS} h (restore drills):"]
    events = drills(session, limit=5)
    if not events:
        lines.append("  no restore drill recorded yet")
    for e in events:
        age = e.detail.get("backup_age_hours")
        lines.append(f"  {e.at:%Y-%m-%d %H:%M} UTC {'passed' if e.outcome == 'ok' else 'FAILED'}, "
                     f"restore took {e.detail.get('seconds')} s, backup "
                     f"{'age unknown' if age is None else f'{age} h old'}")
    return "\n".join(lines)


# --- Gate summary (console) ---------------------------------------------------------

@dataclass
class Gate:
    code: str
    name: str
    target: str
    state: str      # "meets", "misses" or "pending" (not enough data yet)
    verdict: str


def gates(session: Session, owner: Owner, now: datetime, days: int) -> dict:
    voices = voice(session, owner, now, days)
    d = dispatch(session, owner, now, days)
    u = uptime(session, now, days)
    last = next(iter(drills(session, limit=1)), None)

    measured = [v for v in voices if v.trials >= MIN_SAMPLES]
    if any(v.p95 > VOICE_TARGET_P95 for v in measured):
        voice_state = "misses"
    elif len(measured) == len(voices):
        voice_state = "meets"
    else:
        voice_state = "pending"
    voice_gate = Gate("NFR-01", "Voice responsiveness", f"p95 ≤ {VOICE_TARGET_P95:.0f} s in each language",
                      voice_state, " · ".join(f"{'EN' if v.language == 'en' else 'ID'} p95 {_secs(v.p95)} "
                                              f"({v.trials} trials)" for v in voices))

    if d.counted >= MIN_SAMPLES:
        dispatch_state = "meets" if d.share >= DISPATCH_TARGET_SHARE else "misses"
    else:
        dispatch_state = "pending"
    dispatch_gate = Gate("NFR-02", "Reminder dispatch",
                         f"≥ {DISPATCH_TARGET_SHARE:.0%} recorded within {DISPATCH_TARGET_SECONDS} s", dispatch_state,
                         f"{_pct(d.share)} on time ({d.on_time} of {d.counted})")

    if u.expected >= 24 * 60:
        uptime_state = "meets" if u.share >= UPTIME_TARGET else "misses"
    else:
        uptime_state = "pending"
    uptime_gate = Gate("NFR-03", "Availability", f"≥ {UPTIME_TARGET:.0%} monthly", uptime_state,
                       f"{_pct(u.share)} of {u.expected} minutes" if u.since else "No samples yet")

    if last is None:
        recovery_state, recovery_text = "pending", "No restore drill recorded yet"
    else:
        age = last.detail.get("backup_age_hours")
        seconds = last.detail.get("seconds") or 0
        if last.outcome != "ok" or seconds > RTO_HOURS * 3600 or (age is not None and age > RPO_HOURS):
            recovery_state = "misses"
        else:
            recovery_state = "pending" if age is None else "meets"
        recovery_text = (f"Last drill {'passed' if last.outcome == 'ok' else 'failed'}: restore {seconds} s, "
                         f"backup {'age unknown' if age is None else f'{age} h old'}")
    recovery_gate = Gate("NFR-04", "Recovery", f"RPO {RPO_HOURS} h, RTO {RTO_HOURS} h (proposed)",
                         recovery_state, recovery_text)
    return {"gates": [voice_gate, dispatch_gate, uptime_gate, recovery_gate], "voice": voices, "dispatch": d,
            "uptime": u, "drills": drills(session)}
