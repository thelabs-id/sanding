from datetime import UTC, datetime, time, timedelta

from sqlalchemy import func, select

from sanding import scheduling, services
from sanding.models import ReminderOccurrence

from .conftest import make_owner

UTC = UTC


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
    def at(h):
        return datetime(2026, 12, 11, h, 0, tzinfo=UTC)  # WIB = UTC+7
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


def test_dst_gap_moves_one_day_only():
    from datetime import time as t
    from zoneinfo import ZoneInfo
    ny = "America/New_York"
    first = datetime(2027, 3, 13, 7, 30, tzinfo=UTC)  # Sat 02:30 EST
    gap_day = scheduling.next_after(first, "daily", ny, t(2, 30))
    after = scheduling.next_after(gap_day, "daily", ny, t(2, 30))
    def local(d):
        return d.astimezone(ZoneInfo(ny)).strftime("%m-%d %H:%M")
    assert local(gap_day) == "03-14 03:30"  # 02:30 does not exist that day
    assert local(after) == "03-15 02:30"    # and the chosen time returns afterwards


def test_rescheduling_cancels_the_old_due_occurrence(session):
    owner = make_owner(session)
    now = datetime.now(UTC)
    reminder = services.create_reminder(session, owner, title="Call", notes="", recurrence="none",
                                        due_at=now - timedelta(seconds=10), now=now - timedelta(minutes=1))
    session.commit()
    scheduling.record_due(session)
    session.commit()
    services.update_reminder(session, owner, reminder.id, title="Call", notes="", recurrence="none",
                             due_at=now + timedelta(days=1), speak_in_quiet_hours=False)
    session.commit()
    assert services.due_now(session, owner) == []
    assert [o.state for o in session.scalars(select(ReminderOccurrence))] == ["cancelled"]
    assert reminder.status == "active" and reminder.next_due_at == now + timedelta(days=1)


def test_cancelled_reminder_cannot_be_edited_back_to_life(session):
    owner = make_owner(session)
    reminder = services.create_reminder(session, owner, title="x", notes="", recurrence="daily",
                                        due_at=datetime.now(UTC) + timedelta(hours=1))
    services.cancel_reminder(session, owner, reminder.id)
    session.commit()
    try:
        services.update_reminder(session, owner, reminder.id, title="x", notes="", recurrence="daily",
                                 due_at=datetime.now(UTC) + timedelta(hours=2), speak_in_quiet_hours=False)
        raise AssertionError("edited a cancelled reminder")
    except ValueError:
        pass


def test_due_and_upcoming_bounds_without_worker(session):
    owner = make_owner(session)
    now = datetime(2026, 12, 11, 2, 0, tzinfo=UTC)
    services.create_reminder(session, owner, title="Old", notes="", recurrence="none", due_at=now,
                             now=now - timedelta(minutes=5))
    session.commit()
    scheduling.record_due(session, now=now + timedelta(minutes=1))
    session.commit()
    later = now + timedelta(hours=13)  # past expiry; the worker has not swept yet
    assert services.due_now(session, owner, now=later) == []
    services.create_reminder(session, owner, title="Overdue", notes="", recurrence="daily",
                             due_at=later - timedelta(hours=1), now=later - timedelta(hours=2))
    session.commit()
    assert services.upcoming(session, owner, now=later) == []


def test_acknowledge_does_not_overwrite_expiry(session):
    owner = make_owner(session)
    now = datetime.now(UTC)
    services.create_reminder(session, owner, title="x", notes="", recurrence="none", due_at=now - timedelta(seconds=5),
                             now=now - timedelta(minutes=1))
    session.commit()
    scheduling.record_due(session)
    session.commit()
    occurrence = session.scalars(select(ReminderOccurrence)).one()
    scheduling.expire_stale(session, now=now + timedelta(days=1))
    session.commit()
    assert services.acknowledge(session, owner, occurrence.id) is False
    session.refresh(occurrence)
    assert occurrence.state == "expired"


def test_recurring_reminder_first_entered_in_a_dst_gap_keeps_typed_time(session):
    from zoneinfo import ZoneInfo
    owner = make_owner(session, tz="America/New_York")
    due_at, wall = services.parse_local_with_wall("2027-03-14T02:30", "America/New_York")  # does not exist
    reminder = services.create_reminder(session, owner, title="Pills", notes="", recurrence="daily", due_at=due_at,
                                        wall=wall, now=due_at - timedelta(days=1))
    session.commit()
    scheduling.record_due(session, now=due_at + timedelta(minutes=1))
    session.commit()
    session.refresh(reminder)
    assert reminder.next_due_at.astimezone(ZoneInfo("America/New_York")).strftime("%m-%d %H:%M") == "03-15 02:30"


def test_title_only_edit_keeps_the_current_due_occurrence(session):
    owner = make_owner(session)
    now = datetime.now(UTC)
    reminder = services.create_reminder(session, owner, title="Stretch", notes="", recurrence="daily",
                                        due_at=now - timedelta(minutes=1), now=now - timedelta(minutes=5))
    session.commit()
    scheduling.record_due(session)
    session.commit()
    session.refresh(reminder)
    services.update_reminder(session, owner, reminder.id, title="Stretch well", notes="", recurrence="daily",
                             due_at=reminder.next_due_at, speak_in_quiet_hours=False)
    session.commit()
    assert [o.state for o in session.scalars(select(ReminderOccurrence))] == ["due"]


def test_stale_form_resubmitting_the_fired_time_keeps_that_occurrence(session):
    owner = make_owner(session)
    now = datetime.now(UTC)
    fired_at = now - timedelta(seconds=30)
    reminder = services.create_reminder(session, owner, title="Walk", notes="", recurrence="daily",
                                        due_at=fired_at, now=now - timedelta(minutes=5))
    session.commit()
    scheduling.record_due(session)  # fires while the edit form (showing fired_at) is open
    session.commit()
    services.update_reminder(session, owner, reminder.id, title="Walk the dog", notes="", recurrence="daily",
                             due_at=fired_at, speak_in_quiet_hours=False)
    session.commit()
    scheduling.record_due(session)
    session.commit()
    states = [o.state for o in session.scalars(select(ReminderOccurrence))]
    assert states == ["due"] and len(services.due_now(session, owner)) == 1


def test_changing_only_the_wall_time_inside_a_dst_gap_is_saved(session):
    from datetime import time as t
    from zoneinfo import ZoneInfo
    owner = make_owner(session, tz="America/New_York")
    due_230, wall_230 = services.parse_local_with_wall("2027-03-14T02:30", "America/New_York")
    due_330, wall_330 = services.parse_local_with_wall("2027-03-14T03:30", "America/New_York")
    assert due_230 == due_330  # both normalize to the same instant
    reminder = services.create_reminder(session, owner, title="Run", notes="", recurrence="daily", due_at=due_230,
                                        wall=wall_230, now=due_230 - timedelta(days=1))
    services.update_reminder(session, owner, reminder.id, title="Run", notes="", recurrence="daily", due_at=due_330,
                             speak_in_quiet_hours=False, wall=wall_330)
    session.commit()
    assert reminder.anchor_time == t(3, 30)
    following = scheduling.next_after(due_330, "daily", "America/New_York", scheduling.wall_time(reminder))
    assert following.astimezone(ZoneInfo("America/New_York")).strftime("%H:%M") == "03:30"


def test_edit_form_round_trip_inside_a_dst_gap_changes_nothing(session):
    from sanding.timefmt import edit_value
    owner = make_owner(session, tz="America/New_York")
    due_at, wall = services.parse_local_with_wall("2027-03-14T02:30", "America/New_York")
    reminder = services.create_reminder(session, owner, title="Run", notes="", recurrence="daily", due_at=due_at,
                                        wall=wall, now=due_at - timedelta(days=1))
    session.commit()
    shown = edit_value(reminder, "America/New_York")
    assert shown == "2027-03-14T02:30"
    again, again_wall = services.parse_local_with_wall(shown, "America/New_York")
    services.update_reminder(session, owner, reminder.id, title="Run fast", notes="", recurrence="daily",
                             due_at=again, wall=again_wall, speak_in_quiet_hours=False)
    session.commit()
    assert reminder.anchor_time == wall and reminder.title == "Run fast"


def test_edit_form_when_the_dst_gap_crosses_midnight(session):
    from sanding.timefmt import edit_value
    tz = "America/Nuuk"
    owner = make_owner(session, tz=tz)
    due_at, wall = services.parse_local_with_wall("2026-03-28T23:30", tz)  # in a gap that crosses midnight
    reminder = services.create_reminder(session, owner, title="Call", notes="", recurrence="daily", due_at=due_at,
                                        wall=wall, now=due_at - timedelta(days=1))
    session.commit()
    shown = edit_value(reminder, tz)
    assert services.parse_local(shown, tz) == due_at  # the form names the same instant, never a day later
    services.update_reminder(session, owner, reminder.id, title="Call home", notes="", recurrence="daily",
                             due_at=services.parse_local(shown, tz), wall=services.parse_local_with_wall(shown, tz)[1],
                             speak_in_quiet_hours=False, schedule_untouched=True)
    session.commit()
    assert reminder.next_due_at == due_at and reminder.anchor_time == wall and reminder.title == "Call home"


def test_gap_crossing_midnight_does_not_skip_a_day():
    from datetime import time as t
    from zoneinfo import ZoneInfo
    tz = "America/Nuuk"
    due_at = services.parse_local("2026-03-28T23:30", tz)  # fires 00:30 on the 29th (gap)
    following = scheduling.next_after(due_at, "daily", tz, t(23, 30))
    assert following.astimezone(ZoneInfo(tz)).strftime("%m-%d %H:%M") == "03-29 23:30"
    weekly = scheduling.next_after(due_at, "weekly", tz, t(23, 30))
    assert weekly.astimezone(ZoneInfo(tz)).strftime("%m-%d %H:%M") == "04-04 23:30"


def test_calendar_edges_end_the_series_instead_of_crashing():
    from datetime import time as t
    assert scheduling.next_after(datetime(1, 1, 1, 12, tzinfo=UTC), "daily", "UTC", t(12)) == datetime(1, 1, 2, 12, tzinfo=UTC)
    assert scheduling.next_after(datetime(9999, 12, 31, 12, tzinfo=UTC), "daily", "UTC", t(12)) is None


def test_reminder_dates_are_bounded(session):
    owner = make_owner(session)
    for bad in (datetime(1, 1, 1, tzinfo=UTC), datetime(2100, 1, 1, tzinfo=UTC)):
        try:
            services.create_reminder(session, owner, title="x", notes="", recurrence="daily", due_at=bad)
            raise AssertionError(f"accepted {bad}")
        except ValueError:
            pass


def test_one_broken_reminder_does_not_stall_the_others(session, monkeypatch):
    owner = make_owner(session)
    now = datetime.now(UTC)
    broken = services.create_reminder(session, owner, title="broken", notes="", recurrence="daily",
                                      due_at=now - timedelta(minutes=2), now=now - timedelta(minutes=5))
    services.create_reminder(session, owner, title="fine", notes="", recurrence="none",
                             due_at=now - timedelta(minutes=1), now=now - timedelta(minutes=5))
    session.commit()
    real = scheduling.next_after

    def flaky(scheduled_at, recurrence, tz_name, anchor=None):
        if recurrence == "daily":
            raise RuntimeError("boom")
        return real(scheduled_at, recurrence, tz_name, anchor)

    monkeypatch.setattr(scheduling, "next_after", flaky)
    assert scheduling.record_due(session) == 1
    session.commit()
    assert [r.title for _, r in services.due_now(session, owner)] == ["fine"]
    session.refresh(broken)
    assert broken.status == "active" and broken.next_due_at is not None
