from datetime import datetime, time, timedelta, timezone

from sqlalchemy import func, select

from sanding import scheduling, services
from sanding.models import ReminderOccurrence

from .conftest import make_owner

UTC = timezone.utc


def test_occurrence_id_is_stable_across_offsets():
    rid = __import__("uuid").uuid4()
    a = datetime(2026, 12, 12, 2, 0, tzinfo=UTC)
    b = a.astimezone(__import__("zoneinfo").ZoneInfo("Asia/Jakarta"))
    assert scheduling.occurrence_id(rid, a) == scheduling.occurrence_id(rid, b)
    assert scheduling.occurrence_id(rid, a) != scheduling.occurrence_id(rid, a + timedelta(seconds=1))


def test_recurrence_keeps_local_wall_time_and_skips_weekends():
    friday_9_wib = datetime(2026, 12, 11, 2, 0, tzinfo=UTC)  # Fri 09:00 WIB
    assert scheduling.next_after(friday_9_wib, "daily", "Asia/Jakarta") == datetime(2026, 12, 12, 2, 0, tzinfo=UTC)
    assert scheduling.next_after(friday_9_wib, "weekdays", "Asia/Jakarta") == datetime(2026, 12, 14, 2, 0, tzinfo=UTC)
    assert scheduling.next_after(friday_9_wib, "weekly", "Asia/Jakarta") == datetime(2026, 12, 18, 2, 0, tzinfo=UTC)
    assert scheduling.next_after(friday_9_wib, "none", "Asia/Jakarta") is None


def test_quiet_hours_wrap_midnight():
    start, end = time(22, 0), time(7, 0)
    at = lambda h: datetime(2026, 12, 11, h, 0, tzinfo=UTC)  # WIB = UTC+7
    assert scheduling.in_quiet_hours(at(16), "Asia/Jakarta", start, end)       # 23:00 WIB
    assert scheduling.in_quiet_hours(at(23), "Asia/Jakarta", start, end)       # 06:00 WIB
    assert not scheduling.in_quiet_hours(at(2), "Asia/Jakarta", start, end)    # 09:00 WIB


def test_due_reminder_recorded_exactly_once(session):
    owner = make_owner(session)
    now = datetime(2026, 12, 11, 2, 0, tzinfo=UTC)
    reminder = services.create_reminder(session, owner, title="Call the bank", notes="", recurrence="none",
                                        due_at=now + timedelta(minutes=5), now=now)
    session.commit()
    assert scheduling.record_due(session, now=now) == 0
    later = now + timedelta(minutes=6)
    assert scheduling.record_due(session, now=later) == 1
    session.commit()
    assert scheduling.record_due(session, now=later) == 0  # restart / second worker
    assert session.scalar(select(func.count()).select_from(ReminderOccurrence)) == 1
    session.refresh(reminder)
    assert reminder.status == "completed" and reminder.next_due_at is None


def test_missed_recurring_occurrences_expire_without_replay(session):
    owner = make_owner(session)
    start = datetime(2026, 12, 1, 2, 0, tzinfo=UTC)
    reminder = services.create_reminder(session, owner, title="Stand-up", notes="", recurrence="daily",
                                        due_at=start, now=start - timedelta(hours=1))
    session.commit()
    now = start + timedelta(days=3, hours=1)  # worker was down for three days
    assert scheduling.record_due(session, now=now) == 4
    session.commit()
    states = [o.state for o in session.scalars(select(ReminderOccurrence).order_by(ReminderOccurrence.scheduled_at))]
    assert states == ["expired", "expired", "expired", "due"]
    session.refresh(reminder)
    assert reminder.next_due_at == start + timedelta(days=4)


def test_cancel_cancels_pending_occurrences(session):
    owner = make_owner(session)
    now = datetime(2026, 12, 11, 2, 0, tzinfo=UTC)
    reminder = services.create_reminder(session, owner, title="Water plants", notes="", recurrence="daily",
                                        due_at=now, now=now - timedelta(minutes=5))
    session.commit()
    scheduling.record_due(session, now=now + timedelta(minutes=1))
    session.commit()
    services.cancel_reminder(session, owner, reminder.id)
    session.commit()
    assert [o.state for o in session.scalars(select(ReminderOccurrence))] == ["cancelled"]
    assert scheduling.record_due(session, now=now + timedelta(days=2)) == 0


def test_expire_stale(session):
    owner = make_owner(session)
    now = datetime(2026, 12, 11, 2, 0, tzinfo=UTC)
    services.create_reminder(session, owner, title="Once", notes="", recurrence="none", due_at=now,
                             now=now - timedelta(minutes=5))
    session.commit()
    scheduling.record_due(session, now=now + timedelta(minutes=1))
    assert scheduling.expire_stale(session, now=now + timedelta(hours=13)) == 1


def test_owner_scoping(session):
    alice, bob = make_owner(session, "alice"), make_owner(session, "bob")
    reminder = services.create_reminder(session, alice, title="Private", notes="", recurrence="none",
                                        due_at=datetime.now(UTC) + timedelta(days=1))
    session.commit()
    assert services.list_reminders(session, bob) == []
    try:
        services.get_reminder(session, bob, reminder.id)
        raise AssertionError("bob must not see alice's reminder")
    except services.NotFound:
        pass
