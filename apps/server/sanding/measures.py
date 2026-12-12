"""Evidence for the R1 release gate: NFR-01 to NFR-04 (docs/MEASUREMENTS.md).

Targets are the provisional values in REQUIREMENTS.md; the owner agrees the final
thresholds before the pilot. Every figure is computed from records Sanding keeps
itself, and each one says what it does not cover. Where the evidence is missing or
too short, a target reads "not enough data" rather than passing.
"""

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import DateTime, Integer, String, Time, case, cast, delete, func, literal, null, select, union_all
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from .models import AuditEvent, MissedDispatch, Owner, Reminder, ReminderOccurrence, UptimeMinute, VoiceTrial
from .scheduling import anchor_of, next_after

VOICE_TARGET_P95 = 5.0          # NFR-01: seconds, end of utterance to first substantive audible reply
DISPATCH_TARGET_SECONDS = 60    # NFR-02: recorded within 60 s ...
DISPATCH_TARGET_SHARE = 0.95    # ... for at least 95% of due occurrences
UPTIME_TARGET = 0.99            # NFR-03: monthly
MONTH_DAYS = 30                 # NFR-03 is graded over a trailing 30-day month, whatever the page shows
RTO_HOURS, RPO_HOURS = 4, 24    # NFR-04 (proposed)
MIN_SAMPLES = 20                # below this a percentile or share is reported as "not enough data"
UPTIME_KEEP_DAYS = 400
DRILL = "ops.restore_drill"
MINUTE = timedelta(minutes=1)
# Steps allowed when walking a stuck reminder's missed instants with the scheduler's own rule, one
# step at a time (shortcuts can diverge from the scheduler across timezone changes). 100,000 steps
# is about 270 years of a daily reminder and takes well under a second.
WALK_LIMIT = 100_000


def percentile(values: list[float], share: float) -> float | None:
    """Nearest-rank percentile: the smallest value with at least `share` of the values at or below it."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


def minute_of(moment: datetime) -> datetime:
    return moment.replace(second=0, microsecond=0)


# --- NFR-03: availability -------------------------------------------------------
# The scheduler tick and the API probe run independently (worker.py) and write separate columns.

def mark_scheduler(session: Session, now: datetime) -> None:
    stmt = insert(UptimeMinute).values(minute=minute_of(now), scheduler_ok=True)
    session.execute(stmt.on_conflict_do_update(index_elements=["minute"], set_={"scheduler_ok": True}))


def mark_api(session: Session, started: datetime, ok: bool) -> None:
    """Record a probe in the minute it started; one failed probe marks its minute failed."""
    stmt = insert(UptimeMinute).values(minute=minute_of(started), api_ok=ok)
    session.execute(stmt.on_conflict_do_update(index_elements=["minute"], set_={"api_ok": case(
        (UptimeMinute.api_ok.is_(False), False), else_=stmt.excluded.api_ok)}))


def prune_minutes(session: Session, now: datetime) -> None:
    session.execute(delete(UptimeMinute).where(UptimeMinute.minute < now - timedelta(days=UPTIME_KEEP_DAYS)))


def _first_sample(session: Session) -> datetime | None:
    return session.scalar(select(UptimeMinute.minute).order_by(UptimeMinute.minute).limit(1))


def _samples(session: Session, start: datetime, end: datetime) -> dict[datetime, tuple[bool, bool | None]]:
    return {m: (s, a) for m, s, a in session.execute(
        select(UptimeMinute.minute, UptimeMinute.scheduler_ok, UptimeMinute.api_ok)
        .where(UptimeMinute.minute >= start, UptimeMinute.minute < end))}


@dataclass
class Uptime:
    expected: int = 0               # whole minutes in the window since measuring began
    up: int = 0                     # scheduler ran and the API probe passed
    scheduler_down: int = 0         # no scheduler tick: worker, database or VPS down
    api_failed: int = 0             # scheduler ran, the API probe failed
    api_unchecked: int = 0          # scheduler ran, no API probe ran: not evidence of availability
    since: datetime | None = None   # start of the measured window
    outages: list[tuple[datetime, int]] = field(default_factory=list)  # (start, minutes), newest first

    @property
    def down(self) -> int:
        return self.expected - self.up

    @property
    def share(self) -> float | None:
        return self.up / self.expected if self.expected else None


def uptime(session: Session, now: datetime, days: int) -> Uptime:
    end = minute_of(now)  # the minute in progress is not counted
    first = _first_sample(session)
    if first is None or first >= end:
        return Uptime()
    start = max(end - timedelta(days=days), first)
    rows = _samples(session, start, end)
    result = Uptime(since=start)
    run_start, run = None, 0
    moment = start
    while moment < end:
        result.expected += 1
        scheduler_ok, api_ok = rows.get(moment, (False, None))
        if not scheduler_ok:
            result.scheduler_down += 1
        elif api_ok is False:
            result.api_failed += 1
        elif api_ok is None:
            result.api_unchecked += 1
        else:
            result.up += 1
        if scheduler_ok and api_ok:
            if run_start is not None:
                result.outages.append((run_start, run))
            run_start, run = None, 0
        else:
            run_start, run = (run_start or moment), run + 1
        moment += MINUTE
    if run_start is not None:
        result.outages.append((run_start, run))
    result.outages.reverse()
    return result


# --- NFR-02: reminder dispatch ---------------------------------------------------

@dataclass
class Dispatch:
    counted: int = 0
    on_time: int = 0
    unrecorded: int = 0             # overdue by more than the target and still not recorded: misses
    incomplete: bool = False        # a reminder's outstanding instants could not all be enumerated
    p95_seconds: float | None = None
    worst_seconds: float | None = None
    excluded_backdated: int = 0     # due before its schedule took effect: caught up, never owed
    excluded_downtime: int = 0      # the scheduler was down within the occurrence's 60-second deadline
    late: list[tuple[datetime, float, bool]] = field(default_factory=list)  # (due, seconds, recorded)

    @property
    def share(self) -> float | None:
        return self.on_time / self.counted if self.counted else None


def preserve_overdue(session: Session, reminder: Reminder, now: datetime) -> int:
    """Keep the unrecorded, past-deadline instants of a reminder about to be cancelled or rescheduled.

    Called before the cursor (next_due_at) is overwritten: it is the only trace of those misses.
    Instants still inside their deadline are not misses yet and are not kept.
    """
    if reminder.status != "active" or reminder.next_due_at is None:
        return 0
    deadline = now - timedelta(seconds=DISPATCH_TARGET_SECONDS)
    horizon = now - timedelta(days=UPTIME_KEEP_DAYS)
    anchor = anchor_of(reminder.anchor_time, reminder.first_due_at, reminder.timezone)
    instants: list[datetime] = []
    due: datetime | None = reminder.next_due_at
    for _ in range(WALK_LIMIT):
        if due is None or due >= deadline:
            break
        if due >= horizon and due >= reminder.schedule_since:
            instants.append(due)
        due = next_after(due, reminder.recurrence, reminder.timezone, anchor)
    if not instants:
        return 0
    recorded = set(session.scalars(select(ReminderOccurrence.scheduled_at).where(
        ReminderOccurrence.reminder_id == reminder.id, ReminderOccurrence.scheduled_at.in_(instants))))
    rows = [{"owner_id": reminder.owner_id, "workspace_id": reminder.workspace_id, "reminder_id": reminder.id,
             "scheduled_at": i, "abandoned_at": now} for i in instants if i not in recorded]
    if rows:
        session.execute(insert(MissedDispatch).on_conflict_do_nothing(constraint="uq_missed_dispatch"), rows)
    return len(rows)


def dispatch(session: Session, owner: Owner, now: datetime, days: int) -> Dispatch:
    """Due instants in whole minutes of the window, judged once their deadline's minute has closed.

    Only scheduler evidence excuses an occurrence ("while the VPS scheduler and database are
    available"): a failing API probe does not, downtime after the deadline does not, and an
    occurrence already recorded on time is on time whatever happened afterwards.
    """
    start = minute_of(now) - timedelta(days=days)
    # A deadline falling in the minute in progress is not judged: that minute's evidence is incomplete.
    cutoff = minute_of(now) - timedelta(seconds=DISPATCH_TARGET_SECONDS)
    no_time = null().cast(DateTime(timezone=True))
    no_text = null().cast(String)
    schedule = (Reminder.recurrence, Reminder.timezone, Reminder.anchor_time, Reminder.first_due_at)
    recorded = (select(literal("recorded").label("kind"), ReminderOccurrence.scheduled_at.label("due"),
                       ReminderOccurrence.recorded_at.label("at"), Reminder.id,
                       # "since": a catch-up instant predates it (recorded_at), any other does not.
                       case((ReminderOccurrence.catch_up, ReminderOccurrence.recorded_at),
                            else_=ReminderOccurrence.scheduled_at).label("since"), *schedule)
                .join(Reminder, Reminder.id == ReminderOccurrence.reminder_id)
                .where(ReminderOccurrence.owner_id == owner.id, ReminderOccurrence.scheduled_at >= start,
                       ReminderOccurrence.scheduled_at < cutoff))
    # next_due_at is the first instant the worker has not recorded yet, so for an active reminder
    # every instant from it up to the cutoff is outstanding, even when it lies before the window.
    outstanding = (select(literal("outstanding"), Reminder.next_due_at, no_time, Reminder.id, Reminder.schedule_since,
                          *schedule)
                   .where(Reminder.owner_id == owner.id, Reminder.status == "active",
                          Reminder.next_due_at.is_not(None), Reminder.next_due_at < cutoff))
    # Misses kept when a stuck reminder was cancelled or rescheduled (preserve_overdue).
    missed = (select(literal("missed"), MissedDispatch.scheduled_at, MissedDispatch.abandoned_at,
                     MissedDispatch.reminder_id, MissedDispatch.scheduled_at, no_text, no_text,
                     null().cast(Time), no_time)
              .where(MissedDispatch.owner_id == owner.id, MissedDispatch.scheduled_at >= start,
                     MissedDispatch.scheduled_at < cutoff))
    # One statement, one snapshot: a tick committing between two reads cannot drop an occurrence.
    rows = session.execute(union_all(recorded, outstanding, missed)).all()
    items, seen, result = [], set(), Dispatch()
    for kind, due, at, reminder_id, since, *_ in rows:
        if kind == "recorded":
            items.append((due, at, since, at))
            if since <= due:  # a catch-up recording was never owed: it must not hide a kept miss of the same instant
                seen.add((reminder_id, due))
    for kind, due, at, reminder_id, since, *_ in rows:
        if kind == "missed" and (reminder_id is None or (reminder_id, due) not in seen):
            items.append((due, None, since, at))  # late until it was abandoned
            seen.add((reminder_id, due))
    for kind, due, _at, reminder_id, since, recurrence, tz_name, anchor_time, first_due in rows:
        if kind != "outstanding":
            continue
        anchor = anchor_of(anchor_time, first_due, tz_name)
        for _ in range(WALK_LIMIT):
            if due is None or due >= cutoff:
                break
            # An edit can move the cursor back onto an instant that is already recorded: count it once.
            if due >= start and (reminder_id, due) not in seen:
                items.append((due, None, since, now))
            due = next_after(due, recurrence, tz_name, anchor)
        else:
            result.incomplete = True

    first = _first_sample(session)
    samples = _samples(session, start, minute_of(now)) if first is not None else {}

    def scheduler_down(due: datetime) -> bool:
        moment, last = minute_of(due), minute_of(due + timedelta(seconds=DISPATCH_TARGET_SECONDS))
        while moment <= last:
            if first is not None and moment >= first and not samples.get(moment, (False, None))[0]:
                return True
            moment += MINUTE
        return False

    delays = []
    for due, rec, since, ended in items:
        if due < since:
            result.excluded_backdated += 1
            continue
        delay = (ended - due).total_seconds()
        on_time = rec is not None and delay <= DISPATCH_TARGET_SECONDS
        if not on_time and scheduler_down(due):
            result.excluded_downtime += 1
            continue
        result.counted += 1
        delays.append(delay)
        if on_time:
            result.on_time += 1
        else:
            result.unrecorded += rec is None
            result.late.append((due, delay, rec is not None))
    result.p95_seconds = percentile(delays, 0.95)
    result.worst_seconds = max(delays) if delays else None
    result.late.sort(key=lambda item: -item[1])
    del result.late[10:]
    return result


# --- NFR-01: voice responsiveness ------------------------------------------------

@dataclass
class Voice:
    language: str
    trials: int = 0
    no_reply: int = 0
    p50: float | None = None        # math.inf when the share includes trials with no reply
    p95: float | None = None
    replies_ok: int = 0
    feedback_trials: int = 0
    feedback_p95: float | None = None


def _seconds(text: str, what: str) -> float:
    try:
        value = float(text.strip().replace(",", "."))
    except ValueError:
        raise ValueError(f"Enter the {what} in seconds, for example 3.4.") from None
    value = round(value, 2) if math.isfinite(value) else value
    if not math.isfinite(value) or not 0 < value < 120:  # checked after rounding: what is stored is what was checked
        raise ValueError(f"The {what} must be more than 0 and under 120 seconds.")
    return value


def add_trial(session: Session, owner: Owner, workspace_id, language: str, seconds: str, reply_ok: bool,
              note: str, no_reply: bool = False, feedback: str = "") -> VoiceTrial:
    if language not in ("en", "id"):
        raise ValueError("Choose English or Indonesian.")
    value = None if no_reply else _seconds(seconds, "reply time")
    feedback_value = _seconds(feedback, "feedback time") if feedback.strip() else None
    note = " ".join(note.split())
    if len(note) > 120:
        raise ValueError("Keep the note under 120 characters.")
    trial = VoiceTrial(owner_id=owner.id, workspace_id=workspace_id, language=language, seconds=value,
                       feedback_seconds=feedback_value, reply_ok=reply_ok and not no_reply, note=note)
    session.add(trial)
    session.flush()
    return trial


def _trial_scope(session: Session, owner: Owner) -> tuple:
    """Trials belong to the owner's personal workspace, the only one the console shows."""
    from .services import personal_workspace

    return VoiceTrial.owner_id == owner.id, VoiceTrial.workspace_id == personal_workspace(session, owner).id


def delete_trial(session: Session, owner: Owner, trial_id) -> bool:
    return bool(session.execute(delete(VoiceTrial).where(VoiceTrial.id == trial_id, *_trial_scope(session, owner))
                                .returning(VoiceTrial.id)).first())


def recent_trials(session: Session, owner: Owner, limit: int = 8) -> list[VoiceTrial]:
    return list(session.scalars(select(VoiceTrial).where(*_trial_scope(session, owner))
                                .order_by(VoiceTrial.created_at.desc()).limit(limit)))


def voice(session: Session, owner: Owner, now: datetime, days: int) -> list[Voice]:
    rows = session.execute(select(VoiceTrial.language, VoiceTrial.seconds, VoiceTrial.reply_ok,
                                  VoiceTrial.feedback_seconds)
                           .where(*_trial_scope(session, owner),
                                  VoiceTrial.created_at >= now - timedelta(days=days))).all()
    out = []
    for language in ("en", "id"):
        mine = [r for r in rows if r[0] == language]
        times = [math.inf if s is None else s for _, s, _, _ in mine]  # no reply is slower than any reply
        feedback = [f for _, _, _, f in mine if f is not None]
        out.append(Voice(language, len(mine), sum(1 for _, s, _, _ in mine if s is None),
                         percentile(times, 0.5), percentile(times, 0.95), sum(1 for _, _, ok, _ in mine if ok),
                         len(feedback), percentile(feedback, 0.95)))
    return out


# --- NFR-04: recovery -------------------------------------------------------------

def drills(session: Session, limit: int = 10) -> list[AuditEvent]:
    """Newest drill first by when the drill finished, not when its result was saved: a result
    replayed later never hides a newer drill."""
    finished = func.coalesce(AuditEvent.detail["finished_at"].as_integer(),
                             cast(func.extract("epoch", AuditEvent.at), Integer))
    return list(session.scalars(select(AuditEvent).where(AuditEvent.action == DRILL)
                                .order_by(finished.desc(), AuditEvent.at.desc()).limit(limit)))


def record_drill(session: Session, seconds: int, backup_age_seconds: int | None, passed: bool,
                 source: str = "local", finished_at: int | None = None) -> None:
    from .scheduling import utcnow
    from .services import audit

    if source not in ("local", "supplied"):
        raise ValueError("source must be 'local' or 'supplied'")
    now = int(utcnow().timestamp())
    finished_at = now if finished_at is None else int(finished_at)
    if not 0 < finished_at <= now + 300:
        raise ValueError("finished_at must be a Unix time that is not in the future")
    if backup_age_seconds is not None and backup_age_seconds < 0:
        backup_age_seconds = None  # a backup from the future is not evidence
    audit(session, actor="system", action=DRILL, outcome="ok" if passed else "failed", seconds=max(int(seconds), 0),
          backup_age_seconds=backup_age_seconds, source=source, finished_at=finished_at)


def drill_age_hours(event: AuditEvent) -> float | None:
    age = event.detail.get("backup_age_seconds")
    return None if age is None else age / 3600


# --- Formatting --------------------------------------------------------------------

def pct(share: float | None) -> str:
    return "no data" if share is None else f"{share * 100:.2f}%"


def secs(value: float | None) -> str:
    if value is None:
        return "-"
    return "no reply" if math.isinf(value) else f"{value:.1f} s"


def hours(value: float | None) -> str:
    return "age unknown" if value is None else f"{value:.1f} h old"


# --- Gate summary ---------------------------------------------------------------------

@dataclass
class Gate:
    code: str
    name: str
    target: str
    state: str      # "meets", "misses" or "pending" (not enough data yet)
    verdict: str


def voice_gate(voices: list[Voice]) -> Gate:
    measured = [v for v in voices if v.trials >= MIN_SAMPLES]
    if any(v.p95 is not None and v.p95 > VOICE_TARGET_P95 for v in measured):
        state = "misses"
    elif len(measured) == len(voices):
        state = "meets"
    else:
        state = "pending"
    return Gate("NFR-01", "Voice responsiveness", f"p95 ≤ {VOICE_TARGET_P95:.0f} s in each language", state,
                " · ".join(f"{'EN' if v.language == 'en' else 'ID'} p95 {secs(v.p95)} ({v.trials} trials)"
                           for v in voices))


def dispatch_gate(d: Dispatch) -> Gate:
    share = d.share  # None only when nothing was counted
    if d.counted >= MIN_SAMPLES and share is not None and share < DISPATCH_TARGET_SHARE:
        state = "misses"
    elif d.counted >= MIN_SAMPLES and not d.incomplete:
        state = "meets"
    else:
        state = "pending"   # too few occurrences, or the evidence could not be fully enumerated
    verdict = f"{pct(d.share)} on time ({d.on_time} of {d.counted})"
    return Gate("NFR-02", "Reminder dispatch",
                f"≥ {DISPATCH_TARGET_SHARE:.0%} recorded within {DISPATCH_TARGET_SECONDS} s", state,
                verdict + (" · incomplete" if d.incomplete else ""))


def uptime_gate(session: Session, now: datetime) -> Gate:
    """Graded on the trailing month only: a pass needs a full month of evidence, while a miss is
    certain as soon as the downtime already exceeds what a month allows."""
    month = uptime(session, now, MONTH_DAYS)
    allowed = (1 - UPTIME_TARGET) * MONTH_DAYS * 24 * 60
    if month.since is None:
        return Gate("NFR-03", "Availability", f"≥ {UPTIME_TARGET:.0%} over {MONTH_DAYS} days", "pending",
                    "No samples yet")
    observed_days = month.expected / (24 * 60)
    if month.down > allowed:
        state = "misses"
    elif month.expected >= MONTH_DAYS * 24 * 60:
        state = "meets" if month.share is not None and month.share >= UPTIME_TARGET else "misses"
    else:
        state = "pending"
    return Gate("NFR-03", "Availability", f"≥ {UPTIME_TARGET:.0%} over {MONTH_DAYS} days", state,
                f"{pct(month.share)} over {observed_days:.1f} of {MONTH_DAYS} days")


def recovery_gate(last: AuditEvent | None) -> Gate:
    target = f"RPO {RPO_HOURS}\u00a0h, RTO {RTO_HOURS}\u00a0h (proposed)"
    if last is None:
        return Gate("NFR-04", "Recovery", target, "pending", "No restore drill recorded yet")
    age = last.detail.get("backup_age_seconds")
    seconds = last.detail.get("seconds") or 0
    if last.outcome != "ok" or seconds > RTO_HOURS * 3600 or (age is not None and age > RPO_HOURS * 3600):
        state = "misses"
    else:
        state = "pending" if age is None else "meets"
    source = "supplied copy" if last.detail.get("source") == "supplied" else "local copy"
    return Gate("NFR-04", "Recovery", target, state,
                f"Last drill {'passed' if last.outcome == 'ok' else 'failed'}: {seconds} s, "
                f"{source}, {hours(drill_age_hours(last))}")


def gates(session: Session, owner: Owner, now: datetime, days: int) -> dict:
    voices = voice(session, owner, now, days)
    d = dispatch(session, owner, now, days)
    history = drills(session)
    return {"gates": [voice_gate(voices), dispatch_gate(d), uptime_gate(session, now),
                      recovery_gate(history[0] if history else None)],
            "voice": voices, "dispatch": d, "uptime": uptime(session, now, days), "drills": history}


# --- Plain-text report (CLI) -------------------------------------------------------

def report_text(session: Session, owner: Owner, days: int = 30, now: datetime | None = None) -> str:
    from .scheduling import utcnow

    now = now or utcnow()
    summary = gates(session, owner, now, days)
    states = {"meets": "MEETS", "misses": "MISSES", "pending": "NOT ENOUGH DATA"}
    lines = [f"Sanding R1 measurements, last {days} days (targets are provisional)", ""]
    for gate in summary["gates"]:
        lines.append(f"{gate.code} {gate.name} [{states[gate.state]}] target {gate.target}: {gate.verdict}")
    lines += ["", "Voice (hand-timed on the device):"]
    for v in summary["voice"]:
        lines.append(f"  {'English' if v.language == 'en' else 'Indonesian'}: {v.trials} trials "
                     f"({v.no_reply} without reply), p50 {secs(v.p50)}, p95 {secs(v.p95)}, "
                     f"correct {v.replies_ok}/{v.trials}; activation feedback p95 {secs(v.feedback_p95)} "
                     f"({v.feedback_trials} timed)")
    d = summary["dispatch"]
    lines += ["", "Reminder dispatch:",
              f"  {d.on_time}/{d.counted} on time, {d.unrecorded} still unrecorded, p95 {secs(d.p95_seconds)}, "
              f"worst {secs(d.worst_seconds)}",
              f"  not counted: {d.excluded_downtime} with the scheduler down, {d.excluded_backdated} due before their schedule began"]
    u = summary["uptime"]
    lines += ["", "Availability (minute resolution):"]
    if u.since is None:
        lines.append("  no samples yet")
    else:
        lines.append(f"  {pct(u.share)} of {u.expected} minutes since {u.since:%Y-%m-%d %H:%M} UTC: "
                     f"{u.scheduler_down} scheduler down, {u.api_failed} API failing, "
                     f"{u.api_unchecked} API not checked")
        for start, minutes in u.outages[:5]:
            lines.append(f"  down {start:%Y-%m-%d %H:%M} UTC for {minutes} min")
    lines += ["", "Restore drills:"]
    if not summary["drills"]:
        lines.append("  none recorded yet")
    for e in summary["drills"][:5]:
        lines.append(f"  {e.at:%Y-%m-%d %H:%M} UTC {'passed' if e.outcome == 'ok' else 'FAILED'}, "
                     f"{e.detail.get('seconds')} s, {e.detail.get('source', 'local')} copy, "
                     f"{hours(drill_age_hours(e))}")
    return "\n".join(lines)
