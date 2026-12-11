"""Reminder scheduling rules: deterministic, inference-free and idempotent (PRO-01, TASK-01)."""

import logging
import uuid
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from .models import Owner, Reminder, ReminderOccurrence

log = logging.getLogger("sanding.scheduling")
OCCURRENCE_NAMESPACE = uuid.UUID("5a2c1f3e-8d4b-4c6e-9f1a-53414e44494e")
ONE_OFF_EXPIRY = timedelta(hours=12)
MAX_CATCH_UP = 1000


def utcnow():
    return datetime.now(UTC)


def occurrence_id(reminder_id: uuid.UUID, scheduled_at: datetime) -> uuid.UUID:
    """Stable id from the reminder id and the scheduled UTC instant."""
    instant = scheduled_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return uuid.uuid5(OCCURRENCE_NAMESPACE, f"{reminder_id}:{instant}")


def wall_time(reminder: Reminder) -> time:
    """The local time of day the owner chose, kept across DST transitions."""
    return anchor_of(reminder.anchor_time, reminder.first_due_at, reminder.timezone)


def anchor_of(anchor_time: time | None, first_due_at: datetime, tz_name: str) -> time:
    if anchor_time is not None:
        return anchor_time
    return first_due_at.astimezone(ZoneInfo(tz_name)).time().replace(tzinfo=None)


def next_after(scheduled_at: datetime, recurrence: str, tz_name: str, anchor: time | None = None) -> datetime | None:
    """Next occurrence at the anchor wall-clock time in the reminder's timezone.

    The anchor (the owner's chosen time of day) is re-applied on every step, so a
    time that falls in a DST gap moves for that day only and returns afterwards.
    """
    if recurrence == "none":
        return None
    tz = ZoneInfo(tz_name)
    local = scheduled_at.astimezone(tz)
    anchor = anchor or local.time().replace(tzinfo=None)
    step = {"daily": 1, "weekdays": 1, "weekly": 7}[recurrence]
    # The intended calendar date is the one whose anchor time produced this instant. A DST gap can
    # push an occurrence past midnight (23:30 -> 00:30 next day); stepping from the normalized date
    # would then skip a day.
    try:
        candidate = _intended_date(scheduled_at, tz, anchor) + timedelta(days=step)
        if recurrence == "weekdays":
            while candidate.weekday() >= 5:
                candidate += timedelta(days=1)
        return datetime.combine(candidate, anchor, tzinfo=tz).astimezone(UTC)
    except OverflowError:  # beyond the calendar's range: the series ends
        return None


def _intended_date(scheduled_at: datetime, tz: ZoneInfo, anchor: time):
    intended = scheduled_at.astimezone(tz).date()
    if datetime.combine(intended, anchor, tzinfo=tz).astimezone(UTC) != scheduled_at:
        previous = intended - timedelta(days=1)
        if datetime.combine(previous, anchor, tzinfo=tz).astimezone(UTC) == scheduled_at:
            intended = previous
    return intended


def skip_to(scheduled_at: datetime, recurrence: str, tz_name: str, anchor: time, not_before: datetime) -> datetime:
    """An occurrence of the same series at most two weeks before not_before, found in one step.

    Moving the intended local date by whole weeks keeps every recurrence (daily, weekdays,
    weekly) on its pattern, and next_after then continues from it exactly as the scheduler would.
    """
    weeks = (not_before - scheduled_at).days // 7 - 1
    if recurrence == "none" or weeks < 1:
        return scheduled_at
    tz = ZoneInfo(tz_name)
    try:
        day = _intended_date(scheduled_at, tz, anchor) + timedelta(weeks=weeks)
        return datetime.combine(day, anchor, tzinfo=tz).astimezone(UTC)
    except OverflowError:
        return scheduled_at


def expiry_for(scheduled_at: datetime, following: datetime | None) -> datetime:
    """An occurrence stays current for 12 hours, or until the next one if that is sooner."""
    limit = scheduled_at + ONE_OFF_EXPIRY
    return min(limit, following) if following else limit


def in_quiet_hours(moment: datetime, tz_name: str, start: time, end: time) -> bool:
    local = moment.astimezone(ZoneInfo(tz_name)).time()
    if start == end:
        return False
    if start < end:
        return start <= local < end
    return local >= start or local < end


def record_due(session: Session, now: datetime | None = None, limit: int = 100) -> int:
    """Record every due occurrence once. Safe to run concurrently and repeatedly."""
    now = now or utcnow()
    reminders = session.scalars(
        select(Reminder)
        .where(Reminder.status == "active", Reminder.next_due_at.is_not(None), Reminder.next_due_at <= now)
        .order_by(Reminder.next_due_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    ).all()
    recorded = 0
    for reminder in reminders:
        # One reminder that cannot be scheduled must never stall the others, expiry or the heartbeat.
        try:
            with session.begin_nested():
                recorded += _record_reminder(session, reminder, now)
        except Exception:
            log.exception("could not record reminder %s; skipping it this tick", reminder.id)
    return recorded


def _record_reminder(session: Session, reminder: Reminder, now: datetime) -> int:
    recorded = 0
    owner = session.get(Owner, reminder.owner_id)
    anchor = wall_time(reminder)
    scheduled = reminder.next_due_at
    for _ in range(MAX_CATCH_UP):
        following = next_after(scheduled, reminder.recurrence, reminder.timezone, anchor)
        expires = expiry_for(scheduled, following)
        result = session.execute(
            insert(ReminderOccurrence)
            .values(
                id=occurrence_id(reminder.id, scheduled),
                reminder_id=reminder.id,
                owner_id=reminder.owner_id,
                workspace_id=reminder.workspace_id,
                scheduled_at=scheduled,
                recorded_at=now,
                expires_at=expires,
                state="due" if expires > now else "expired",
                in_quiet_hours=in_quiet_hours(scheduled, owner.timezone, owner.quiet_start, owner.quiet_end),
            )
            .on_conflict_do_nothing(index_elements=["id"])
            .returning(ReminderOccurrence.id)
        )
        recorded += len(result.all())
        if following is None or following > now:
            break
        scheduled = following
    reminder.next_due_at = following
    if following is None:
        reminder.status = "completed"
    return recorded


def expire_stale(session: Session, now: datetime | None = None) -> int:
    now = now or utcnow()
    result = session.execute(
        update(ReminderOccurrence)
        .where(ReminderOccurrence.state == "due", ReminderOccurrence.expires_at <= now)
        .values(state="expired")
        .returning(ReminderOccurrence.id)
    )
    return len(result.all())


def cancel_open_occurrences(session: Session, reminder: Reminder, keep_at: datetime | None = None) -> int:
    """Cancel occurrences that are still due, e.g. when a reminder is cancelled or rescheduled.

    keep_at spares the occurrence at that instant (it belongs to the new schedule too)."""
    conditions = [ReminderOccurrence.reminder_id == reminder.id, ReminderOccurrence.state == "due"]
    if keep_at is not None:
        conditions.append(ReminderOccurrence.scheduled_at != keep_at)
    result = session.execute(
        update(ReminderOccurrence)
        .where(*conditions)
        .values(state="cancelled")
        .returning(ReminderOccurrence.id)
    )
    return len(result.all())


def cancel_pending(session: Session, reminder: Reminder) -> int:
    """Cancelling a reminder cancels its pending occurrences."""
    reminder.status = "cancelled"
    reminder.next_due_at = None
    return cancel_open_occurrences(session, reminder)
