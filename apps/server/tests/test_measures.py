import logging
import math
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from sanding import measures, scheduling, services, worker
from sanding.models import AuditEvent, MissedDispatch, Reminder, ReminderOccurrence, UptimeMinute, VoiceTrial
from sanding.web.app import QuietHealthProbes

from .conftest import make_owner
from .test_web import client, csrf_of, login  # noqa: F401 (client is a fixture)

NOW = datetime(2026, 12, 11, 12, 0, 30, tzinfo=UTC)
MIN = timedelta(minutes=1)


def minutes(start, count):
    return [start + i * MIN for i in range(count)]


def healthy(session, moments, api_ok=True):
    """Minutes in which the scheduler ran (and the API probe gave api_ok); merges with existing rows."""
    rows = [{"minute": measures.minute_of(m), "scheduler_ok": True, "api_ok": api_ok} for m in moments]
    stmt = pg_insert(UptimeMinute)
    session.execute(stmt.on_conflict_do_update(index_elements=["minute"], set_={"scheduler_ok": True}), rows)
    session.commit()


def test_percentile_is_nearest_rank():
    assert measures.percentile([], 0.95) is None
    assert measures.percentile([3.0], 0.95) == 3.0
    values = [float(v) for v in range(1, 21)]  # 1..20
    assert measures.percentile(values, 0.95) == 19.0
    assert measures.percentile(values, 0.5) == 10.0
    assert measures.percentile(values[:19] + [math.inf], 0.95) == 19.0
    assert measures.percentile(values[:18] + [math.inf, math.inf], 0.95) == math.inf


@pytest.mark.parametrize(("first", "second", "result"), [(True, False, False), (False, True, False), (True, True, True)])
def test_a_failed_probe_marks_its_minute_failed(session, first, second, result):
    measures.mark_api(session, NOW, first)
    measures.mark_api(session, NOW + timedelta(seconds=20), second)
    session.commit()
    row = session.scalar(select(UptimeMinute))
    assert row.api_ok is result and row.scheduler_ok is False  # a probe alone is not scheduler evidence
    measures.mark_scheduler(session, NOW)
    session.commit()
    session.expire_all()
    assert session.scalar(select(UptimeMinute.scheduler_ok)) is True
    assert session.scalar(select(UptimeMinute.api_ok)) is result


def test_uptime_classifies_every_minute_since_measuring_began(session):
    start = NOW.replace(second=0) - 10 * MIN
    healthy(session, minutes(start, 3))                                   # up
    for moment in minutes(start + 5 * MIN, 2):                            # API failing
        measures.mark_scheduler(session, moment)
        measures.mark_api(session, moment, False)
    healthy(session, minutes(start + 7 * MIN, 1), api_ok=None)            # API not checked
    healthy(session, minutes(start + 8 * MIN, 3))                         # up, includes the current minute
    u = measures.uptime(session, NOW, days=30)
    assert u.since == start                       # nothing before the first sample counts as down
    assert u.expected == 10                       # the current minute is still in progress
    assert (u.up, u.scheduler_down, u.api_failed, u.api_unchecked) == (5, 2, 2, 1)
    assert u.share == pytest.approx(0.5)
    assert u.outages == [(start + 3 * MIN, 5)]


def test_uptime_without_samples_reports_nothing(session):
    u = measures.uptime(session, NOW, days=30)
    assert u.since is None and u.share is None


def test_monthly_availability_needs_a_month_but_fails_early(session):
    now = NOW
    start = now.replace(second=0) - timedelta(days=2)
    healthy(session, minutes(start, 2 * 24 * 60 + 1))
    assert measures.uptime_gate(session, now).state == "pending"          # two clean days are not a month
    session.execute(UptimeMinute.__table__.delete().where(UptimeMinute.minute >= start + timedelta(hours=10),
                                                         UptimeMinute.minute < start + timedelta(hours=18)))
    session.commit()
    gate = measures.uptime_gate(session, now)
    assert gate.state == "misses"                 # 480 min down already exceeds 1% of a month (432)
    assert measures.uptime(session, now, 7).share < 1


def test_monthly_availability_ignores_the_selected_window(session):
    now = NOW
    start = now.replace(second=0) - timedelta(days=31)
    healthy(session, minutes(start, 31 * 24 * 60 + 1))
    assert measures.uptime_gate(session, now).state == "meets"
    session.execute(UptimeMinute.__table__.delete().where(UptimeMinute.minute >= now - timedelta(days=20),
                                                         UptimeMinute.minute < now - timedelta(days=20) + 500 * MIN))
    session.commit()
    assert measures.uptime(session, now, 7).share == 1                  # the last week was clean ...
    assert measures.gates(session, make_owner(session), now, 7)["gates"][2].state == "misses"  # ... the month was not


def add_reminder(session, owner, created_at, next_due_at=None, status="active"):
    reminder = Reminder(owner_id=owner.id, workspace_id=services.personal_workspace(session, owner).id,
                        title="Stretch", timezone="UTC", first_due_at=created_at, recurrence="daily",
                        next_due_at=next_due_at, status=status, created_at=created_at,
                        schedule_since=created_at)
    session.add(reminder)
    session.flush()
    return reminder


def occur(session, reminder, scheduled, delay_seconds):
    # catch_up as the scheduler sets it: the instant predates the schedule in force when recorded.
    session.add(ReminderOccurrence(id=uuid.uuid4(), reminder_id=reminder.id, owner_id=reminder.owner_id,
                                   workspace_id=reminder.workspace_id, scheduled_at=scheduled,
                                   recorded_at=scheduled + timedelta(seconds=delay_seconds),
                                   expires_at=scheduled + timedelta(hours=1),
                                   catch_up=scheduled < reminder.schedule_since))


def test_dispatch_uses_scheduler_evidence_within_each_deadline(session):
    owner = make_owner(session)
    base = NOW.replace(second=0) - timedelta(hours=2)
    healthy(session, minutes(base, 60))                        # scheduler up for an hour, then down ...
    healthy(session, minutes(base + 90 * MIN, 31))             # ... for 30 minutes, then up again
    for moment in minutes(base + 40 * MIN, 2):                 # the API failed here, the scheduler did not
        measures.mark_api(session, moment, False)
    session.commit()
    reminder = add_reminder(session, owner, created_at=base)
    occur(session, reminder, base + 5 * MIN, 10)               # on time
    occur(session, reminder, base + 10 * MIN, 15)              # on time
    occur(session, reminder, base + 20 * MIN, 75)              # late while the scheduler was up: a miss
    occur(session, reminder, base + 40 * MIN + timedelta(seconds=5), 90)  # API down only: still a miss
    occur(session, reminder, base + 30 * MIN, 3000)           # missed while up; a later outage does not excuse it
    occur(session, reminder, base + 70 * MIN, 1300)            # due while the scheduler was down: excluded
    occur(session, reminder, base + 59 * MIN + timedelta(seconds=30), 1900)  # deadline ran into the outage: excluded
    backdated = add_reminder(session, owner, created_at=base + 30 * MIN)
    occur(session, backdated, base + 25 * MIN, 300)            # created already overdue
    session.commit()

    d = measures.dispatch(session, owner, NOW, days=7)
    assert (d.counted, d.on_time, d.unrecorded) == (5, 2, 0)
    assert (d.excluded_downtime, d.excluded_backdated) == (2, 1)
    assert [seconds for _, seconds, _ in d.late] == [3000, 90, 75]


def test_dispatch_counts_overdue_unrecorded_reminders_as_misses(session):
    owner = make_owner(session)
    healthy(session, minutes(NOW.replace(second=0) - 30 * MIN, 31))
    add_reminder(session, owner, created_at=NOW - timedelta(hours=1), next_due_at=NOW - 10 * MIN)  # stuck
    add_reminder(session, owner, created_at=NOW - timedelta(hours=1), next_due_at=NOW - timedelta(seconds=20))
    add_reminder(session, owner, created_at=NOW - timedelta(hours=1), next_due_at=NOW - 5 * MIN, status="cancelled")
    session.commit()
    d = measures.dispatch(session, owner, NOW, days=7)
    assert (d.counted, d.on_time, d.unrecorded) == (1, 0, 1)   # the one inside its deadline is not judged yet
    assert d.late[0][2] is False and d.late[0][1] == pytest.approx(600)


def test_a_stuck_recurring_reminder_counts_every_missed_instant_in_the_window(session):
    owner = make_owner(session)
    healthy(session, minutes(NOW.replace(second=0) - timedelta(days=9), 9 * 24 * 60 + 1))
    stuck_since = NOW.replace(second=0) - timedelta(days=8, hours=1)     # before the 7-day window
    add_reminder(session, owner, created_at=stuck_since - timedelta(days=1), next_due_at=stuck_since)
    session.commit()
    d = measures.dispatch(session, owner, NOW, days=7)
    assert (d.counted, d.unrecorded, d.on_time) == (7, 7, 0)            # one per day inside the window
    assert measures.dispatch(session, owner, NOW, days=30).unrecorded == 9      # 8 days ago through 1 hour ago


@pytest.mark.parametrize("recurrence", ["daily", "weekdays", "weekly"])
def test_a_reminder_stuck_for_years_still_counts_every_miss_in_the_window(session, recurrence):
    owner = make_owner(session)
    tz = "America/New_York"                      # crosses DST many times in three years
    healthy(session, minutes(NOW.replace(second=0) - timedelta(days=31), 31 * 24 * 60 + 1))
    stuck_since = datetime(2023, 11, 28, 7, 30, tzinfo=UTC)     # about 1,110 days before NOW
    reminder = add_reminder(session, owner, created_at=stuck_since - timedelta(days=1), next_due_at=stuck_since)
    reminder.recurrence, reminder.timezone, reminder.first_due_at = recurrence, tz, stuck_since
    session.commit()

    start = NOW.replace(second=0) - timedelta(days=30)
    cutoff = NOW.replace(second=0) - timedelta(seconds=60)
    anchor, due, expected = scheduling.wall_time(reminder), stuck_since, []
    while due < cutoff:                          # brute force, no cap: what the scheduler would produce
        if due >= start:
            expected.append(due)
        due = scheduling.next_after(due, recurrence, tz, anchor)
    d = measures.dispatch(session, owner, NOW, days=30)
    assert not d.incomplete and d.unrecorded == len(expected) > 0
    # The ten listed misses are the oldest ones (largest delay), and they are real instants of the series.
    assert sorted(due for due, _, _ in d.late) == expected[:10]


def test_weekly_instants_follow_the_scheduler_across_a_skipped_calendar_day(session):
    """Pacific/Apia skipped Friday 30 December 2011: the scheduler moves a weekly Friday reminder to Saturdays."""
    owner = make_owner(session)
    now = datetime(2026, 11, 20, 0, 0, 30, tzinfo=UTC)
    healthy(session, minutes(now.replace(second=0) - timedelta(days=8), 8 * 24 * 60 + 1))
    stuck = datetime(2011, 12, 23, 9, 0, tzinfo=ZoneInfo("Pacific/Apia")).astimezone(UTC)
    reminder = add_reminder(session, owner, created_at=stuck - timedelta(days=1), next_due_at=stuck)
    reminder.recurrence, reminder.timezone, reminder.first_due_at = "weekly", "Pacific/Apia", stuck
    session.commit()
    anchor, due, walk = scheduling.wall_time(reminder), stuck, []
    while due < now:
        walk.append(due)
        due = scheduling.next_after(due, "weekly", "Pacific/Apia", anchor)
    d = measures.dispatch(session, owner, now, days=7)
    in_window = [w for w in walk if w >= now.replace(second=0) - timedelta(days=7)]
    assert [due for due, _, _ in d.late] == in_window and len(in_window) == 1
    assert in_window[0].astimezone(ZoneInfo("Pacific/Apia")).strftime("%A") == "Saturday"


def test_an_incomplete_walk_never_passes(session, monkeypatch):
    owner = make_owner(session)
    base = NOW.replace(second=0) - timedelta(days=2)
    healthy(session, minutes(base, 2 * 24 * 60 + 1))
    reminder = add_reminder(session, owner, created_at=base - timedelta(days=1))
    for i in range(25):
        occur(session, reminder, base + i * 30 * MIN, 5)
    add_reminder(session, owner, created_at=base - timedelta(days=60), next_due_at=base - timedelta(days=40))
    session.commit()
    monkeypatch.setattr(measures, "WALK_LIMIT", 3)
    d = measures.dispatch(session, owner, NOW, days=30)
    assert d.incomplete and d.share == 1
    assert measures.dispatch_gate(d).state == "pending"


def test_a_rewound_cursor_does_not_count_a_recorded_occurrence_twice(session):
    owner = make_owner(session)
    healthy(session, minutes(NOW.replace(second=0) - 60 * MIN, 61))
    due = NOW.replace(second=0) - 30 * MIN
    reminder = add_reminder(session, owner, created_at=due - timedelta(hours=1), next_due_at=due)  # edited back
    reminder.recurrence = "none"
    occur(session, reminder, due, 4)
    session.commit()
    d = measures.dispatch(session, owner, NOW, days=7)
    assert (d.counted, d.on_time, d.unrecorded) == (1, 1, 0)


def test_dispatch_waits_for_the_deadline_minute_to_close(session):
    owner = make_owner(session)
    now = NOW.replace(second=10)                                         # 12:00:10, minute in progress
    healthy(session, minutes(now.replace(second=0) - 10 * MIN, 10))     # no tick yet in 12:00
    reminder = add_reminder(session, owner, created_at=now - timedelta(hours=1))
    occur(session, reminder, now - timedelta(seconds=65), 90)            # due 11:59:05, deadline in 12:00
    occur(session, reminder, now - timedelta(seconds=125), 70)           # due 11:58:05, deadline closed: late
    session.commit()
    d = measures.dispatch(session, owner, now, days=7)
    assert (d.counted, d.on_time, d.excluded_downtime) == (1, 0, 0)


def test_an_on_time_recording_is_never_excused_away(session):
    owner = make_owner(session)
    base = NOW.replace(second=0) - 20 * MIN
    healthy(session, [base])                                              # the scheduler ran at the due minute ...
    healthy(session, minutes(base + 2 * MIN, 10))                         # ... then missed the next one
    reminder = add_reminder(session, owner, created_at=base - timedelta(hours=1))
    occur(session, reminder, base + timedelta(seconds=40), 10)            # recorded on time before the gap
    session.commit()
    d = measures.dispatch(session, owner, NOW, days=7)
    assert (d.counted, d.on_time, d.excluded_downtime) == (1, 1, 0)


def test_dispatch_window_uses_whole_minutes(session):
    owner = make_owner(session)
    start = NOW.replace(second=0) - timedelta(days=7)
    healthy(session, [start])                                   # the window's first minute was healthy
    reminder = add_reminder(session, owner, created_at=start - timedelta(hours=1))
    occur(session, reminder, start + timedelta(seconds=10), 5)
    occur(session, reminder, NOW.replace(second=0) + timedelta(seconds=5), 1)  # the minute in progress: deferred
    healthy(session, minutes(start + MIN, 2))
    session.commit()
    d = measures.dispatch(session, owner, NOW, days=7)
    assert (d.counted, d.on_time, d.excluded_downtime) == (1, 1, 0)


def test_dispatch_belongs_to_the_owner(session):
    owner = make_owner(session)
    other = make_owner(session, username="other")
    healthy(session, minutes(NOW.replace(second=0) - 30 * MIN, 31))
    occur(session, add_reminder(session, other, NOW - timedelta(hours=1)), NOW - 10 * MIN, 5)
    session.commit()
    assert measures.dispatch(session, owner, NOW, days=7).counted == 0
    assert measures.dispatch(session, other, NOW, days=7).counted == 1


def test_voice_trials_validate_and_summarise(session):
    owner = make_owner(session)
    ws = services.personal_workspace(session, owner).id
    for language, seconds, message in [("fr", "3", "English or Indonesian"), ("en", "soon", "reply time in seconds"),
                                       ("en", "0", "more than 0"), ("en", "120", "under 120"),
                                       ("en", "nan", "more than 0"), ("en", "inf", "more than 0"),
                                       ("en", "0.004", "more than 0"), ("en", "119.999", "under 120"),
                                       ("en", "", "reply time in seconds")]:
        with pytest.raises(ValueError, match=message):
            measures.add_trial(session, owner, ws, language, seconds, True, "")
    with pytest.raises(ValueError, match="feedback time"):
        measures.add_trial(session, owner, ws, "en", "3", True, "", feedback="-1")
    with pytest.raises(ValueError, match="120 characters"):
        measures.add_trial(session, owner, ws, "en", "3", True, "x" * 121)
    trial = measures.add_trial(session, owner, ws, "id", "4,25", True, "  cuaca   hari ini ", feedback="0.8")
    assert (trial.seconds, trial.feedback_seconds, trial.note) == (4.25, 0.8, "cuaca hari ini")
    silent = measures.add_trial(session, owner, ws, "id", "", True, "", no_reply=True)
    assert (silent.seconds, silent.reply_ok) == (None, False)   # no reply is never a correct reply
    for value in range(1, 21):
        measures.add_trial(session, owner, ws, "en", str(value), True, "")
    session.commit()
    en, id_ = measures.voice(session, owner, datetime.now(UTC), days=7)
    assert (en.trials, en.p50, en.p95, en.replies_ok, en.no_reply) == (20, 10.0, 19.0, 20, 0)
    assert (id_.trials, id_.no_reply, id_.p95, id_.replies_ok) == (2, 1, math.inf, 1)
    assert (id_.feedback_trials, id_.feedback_p95) == (1, 0.8)


def test_voice_gate_counts_no_reply_as_a_miss(session):
    owner = make_owner(session)
    ws = services.personal_workspace(session, owner).id
    for i in range(20):
        measures.add_trial(session, owner, ws, "en", "2", True, "", no_reply=i < 2)   # 10% without a reply
        measures.add_trial(session, owner, ws, "id", "3", True, "")
    session.commit()
    gate = measures.gates(session, owner, datetime.now(UTC), 30)["gates"][0]
    assert gate.state == "misses" and "EN p95 no reply" in gate.verdict


def test_gates_report_pending_until_there_is_enough_data(session):
    owner = make_owner(session)
    states = {g.code: g.state for g in measures.gates(session, owner, NOW, 30)["gates"]}
    assert states == {"NFR-01": "pending", "NFR-02": "pending", "NFR-03": "pending", "NFR-04": "pending"}


@pytest.mark.parametrize(("seconds", "age", "passed", "state"), [
    (900, 10 * 3600, True, "meets"),
    (900, 24 * 3600 + 120, True, "misses"),     # two minutes past the RPO is a miss, not "24.0 h"
    (900, None, True, "pending"),               # age unknown: not evidence either way
    (5 * 3600, 3600, True, "misses"),           # slower than the RTO
    (60, 3600, False, "misses"),
])
def test_recovery_gate(session, seconds, age, passed, state):
    measures.record_drill(session, seconds, age, passed, "supplied")
    session.commit()
    gate = measures.recovery_gate(measures.drills(session)[0])
    assert gate.state == state and "supplied copy" in gate.verdict


def test_record_drill_rejects_future_backups_and_unknown_sources(session):
    measures.record_drill(session, 30, -600, True)
    session.commit()
    detail = session.scalar(select(AuditEvent)).detail
    assert detail.pop("finished_at") > 0
    assert detail == {"seconds": 30, "backup_age_seconds": None, "source": "local"}
    with pytest.raises(ValueError):
        measures.record_drill(session, 30, 60, True, "offsite?")


def test_worker_tick_never_waits_on_the_api(session, monkeypatch):
    def no_network(*_args, **_kwargs):
        raise AssertionError("the scheduler tick must not touch the network")

    monkeypatch.setattr(worker.urllib.request, "urlopen", no_network)
    monkeypatch.setenv("SANDING_API_PROBE_URL", "http://127.0.0.1:9/readyz")
    worker.tick()
    row = session.scalar(select(UptimeMinute))
    assert row.scheduler_ok is True and row.api_ok is None


def test_probe_loop_records_failures_in_the_minute_it_started(session, monkeypatch):
    calls = []

    def probe(url):
        calls.append(url)
        worker.stop.set()       # run once
        return False

    monkeypatch.setattr(worker, "probe_api", probe)
    worker.stop.clear()
    try:
        worker.probe_loop("http://api:8000/readyz")
    finally:
        worker.stop.clear()
    assert calls == ["http://api:8000/readyz"]
    row = session.scalar(select(UptimeMinute))
    assert row.api_ok is False and row.scheduler_ok is False
    assert worker.probe_api("http://127.0.0.1:9/readyz") is False   # nothing listens there


def test_report_text_covers_every_target(session):
    owner = make_owner(session)
    text = measures.report_text(session, owner, days=30)
    for code in ("NFR-01", "NFR-02", "NFR-03", "NFR-04"):
        assert code in text
    assert "NOT ENOUGH DATA" in text and "none recorded yet" in text


def test_measurements_page_logs_and_removes_trials(client, session):
    owner = make_owner(session)
    other = make_owner(session, username="other")
    foreign = measures.add_trial(session, other, services.personal_workspace(session, other).id, "en", "2", True, "")
    session.commit()
    login(client)
    page = client.get("/measurements")
    assert page.status_code == 200 and "Log a voice trial" in page.text and "NFR-04" in page.text
    token = csrf_of(page)
    r = client.post("/measurements/voice", data={"language": "en", "seconds": "3.2", "reply_ok": "on",
                                                 "feedback": "0.9", "note": "weather", "csrf": token},
                    follow_redirects=False)
    assert r.status_code == 303
    r = client.post("/measurements/voice", data={"language": "id", "no_reply": "on", "reply_ok": "on", "csrf": token},
                    follow_redirects=False)
    assert r.status_code == 303
    r = client.post("/measurements/voice", data={"language": "en", "seconds": "-1", "csrf": token})
    assert "more than 0" in r.text
    assert client.post("/measurements/voice", data={"language": "en", "seconds": "3", "csrf": "bad"}).status_code == 403
    mine = session.scalars(select(VoiceTrial).where(VoiceTrial.owner_id == owner.id)
                           .order_by(VoiceTrial.created_at)).all()
    assert [(t.language, t.seconds, t.feedback_seconds, t.reply_ok) for t in mine] == [
        ("en", 3.2, 0.9, True), ("id", None, None, False)]
    assert "no reply" in client.get("/measurements").text
    assert client.post(f"/measurements/voice/{foreign.id}/delete", data={"csrf": token}).status_code == 404
    assert client.post("/measurements/voice/not-a-uuid/delete", data={"csrf": token}).status_code == 404
    for trial in mine:
        assert client.post(f"/measurements/voice/{trial.id}/delete", data={"csrf": token},
                           follow_redirects=False).status_code == 303
    session.expire_all()
    assert [t.id for t in session.scalars(select(VoiceTrial))] == [foreign.id]
    assert client.get("/measurements?days=7").status_code == 200


def test_successful_health_probes_stay_out_of_the_access_log():
    def record(path, status):
        return logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                                 ("10.0.0.2:5000", "GET", path, "1.1", status), None)

    quiet = QuietHealthProbes()
    assert not quiet.filter(record("/readyz", 200)) and not quiet.filter(record("/healthz", 200))
    assert not quiet.filter(record("/readyz?x=1", 200))
    assert quiet.filter(record("/readyz", 503))        # a failing probe is still logged
    assert quiet.filter(record("/memory", 200))


def stuck_daily(session, owner, since):
    reminder = add_reminder(session, owner, created_at=since - timedelta(days=1), next_due_at=since)
    reminder.first_due_at = since
    session.commit()
    return reminder


def test_cleaning_up_a_stuck_reminder_keeps_its_misses(session):
    owner = make_owner(session)
    now = datetime.now(UTC)
    healthy(session, minutes(now.replace(second=0, microsecond=0) - timedelta(days=3), 3 * 24 * 60 + 2))
    cancelled = stuck_daily(session, owner, now - timedelta(days=1, minutes=10))    # 2 missed instants
    rescheduled = stuck_daily(session, owner, now - timedelta(hours=2))              # 1 missed instant
    assert measures.dispatch(session, owner, now, days=7).unrecorded == 3

    services.cancel_reminder(session, owner, cancelled.id)
    services.update_reminder(session, owner, rescheduled.id, title="Stretch", notes="", recurrence="daily",
                             due_at=now + timedelta(days=1), speak_in_quiet_hours=False)
    session.commit()
    after = datetime.now(UTC)
    d = measures.dispatch(session, owner, after, days=7)
    assert (d.counted, d.unrecorded, d.on_time) == (3, 3, 0)             # the misses stay
    assert all(not recorded for _, _, recorded in d.late)


def test_cancelling_before_the_deadline_creates_no_miss(session):
    owner = make_owner(session)
    now = datetime.now(UTC)
    reminder = stuck_daily(session, owner, now - timedelta(seconds=20))    # due, but still inside its 60 s
    services.cancel_reminder(session, owner, reminder.id)
    session.commit()
    assert session.scalars(select(MissedDispatch)).all() == []


def test_a_kept_miss_that_was_recorded_counts_once(session):
    owner = make_owner(session)
    now = datetime.now(UTC)
    due = (now - timedelta(minutes=30)).replace(second=0, microsecond=0)
    healthy(session, minutes(due - 10 * MIN, 41))
    reminder = stuck_daily(session, owner, due)
    occur(session, reminder, due, 5)                                       # recorded, cursor not yet moved
    session.commit()
    services.cancel_reminder(session, owner, reminder.id)
    session.commit()
    assert session.scalars(select(MissedDispatch)).all() == []           # nothing to keep: it was recorded
    d = measures.dispatch(session, owner, datetime.now(UTC), days=7)
    assert (d.counted, d.on_time) == (1, 1)


def test_a_replayed_older_drill_never_hides_a_newer_one(session):
    now = int(datetime.now(UTC).timestamp())
    measures.record_drill(session, 600, 3600, False, finished_at=now - 600)    # the newer drill failed
    measures.record_drill(session, 600, 3600, True, finished_at=now - 7200)    # an older pass, replayed later
    session.commit()
    assert measures.recovery_gate(measures.drills(session)[0]).state == "misses"
    with pytest.raises(ValueError, match="future"):
        measures.record_drill(session, 600, 3600, True, finished_at=now + 3600)


def test_a_backdated_schedule_edit_owes_nothing_before_the_edit(session):
    owner = make_owner(session)
    now = datetime.now(UTC)
    healthy(session, minutes(now.replace(second=0, microsecond=0) - timedelta(days=9), 9 * 24 * 60 + 2))
    old = now - timedelta(days=8, hours=2)
    genuine = stuck_daily(session, owner, old)                   # missed 8 daily instants under the old schedule
    reminder = add_reminder(session, owner, created_at=now - timedelta(days=30), next_due_at=now + timedelta(days=3))
    reminder.first_due_at, reminder.recurrence = now + timedelta(days=3), "weekly"
    session.commit()

    # The weekly reminder becomes daily, starting seven days ago; the stuck one is moved to tomorrow.
    services.update_reminder(session, owner, reminder.id, title="Stretch", notes="", recurrence="daily",
                             due_at=now - timedelta(days=7), speak_in_quiet_hours=False)
    services.update_reminder(session, owner, genuine.id, title="Stretch", notes="", recurrence="daily",
                             due_at=now + timedelta(days=1), speak_in_quiet_hours=False)
    session.commit()
    d = measures.dispatch(session, owner, datetime.now(UTC), days=7)
    assert (d.excluded_backdated, d.unrecorded, d.counted) == (7, 7, 7)   # owed nothing before the edit

    # The scheduler catches the backdated instants up (catch_up rows); a later edit cannot make them owed.
    assert scheduling.record_due(session, datetime.now(UTC)) >= 7
    session.commit()
    services.update_reminder(session, owner, reminder.id, title="Stretch", notes="", recurrence="weekly",
                             due_at=now + timedelta(days=2), speak_in_quiet_hours=False)
    session.commit()
    d = measures.dispatch(session, owner, datetime.now(UTC), days=7)
    assert (d.excluded_backdated, d.unrecorded, d.counted, d.on_time) == (7, 7, 7, 0)


def test_a_catch_up_recording_never_hides_a_kept_miss_of_the_same_instant(session):
    owner = make_owner(session)
    now = datetime.now(UTC)
    healthy(session, minutes(now.replace(second=0, microsecond=0) - timedelta(hours=3), 3 * 60 + 2))
    missed = now - timedelta(hours=1)
    reminder = stuck_daily(session, owner, missed)                  # never recorded while the scheduler was up
    services.update_reminder(session, owner, reminder.id, title="Stretch", notes="", recurrence="weekly",
                             due_at=missed, speak_in_quiet_hours=False)   # the new schedule reuses the missed instant
    session.commit()
    assert scheduling.record_due(session, datetime.now(UTC)) >= 1   # recorded as catch-up under the new schedule
    session.commit()
    d = measures.dispatch(session, owner, datetime.now(UTC), days=7)
    assert (d.counted, d.unrecorded, d.on_time, d.excluded_backdated) == (1, 1, 0, 1)
