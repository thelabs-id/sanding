import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from sanding import measures, services, worker
from sanding.models import Reminder, ReminderOccurrence, UptimeMinute, VoiceTrial

from .conftest import make_owner
from .test_web import client, csrf_of, login  # noqa: F401 (client is a fixture)

NOW = datetime(2026, 12, 11, 12, 0, 30, tzinfo=UTC)


def minutes(start, count):
    return [start + timedelta(minutes=i) for i in range(count)]


def sample(session, moments, api_ok=True):
    for moment in moments:
        measures.record_minute(session, moment, api_ok)
    session.commit()


def test_percentile_is_nearest_rank():
    assert measures.percentile([], 0.95) is None
    assert measures.percentile([3.0], 0.95) == 3.0
    values = [float(v) for v in range(1, 21)]  # 1..20
    assert measures.percentile(values, 0.95) == 19.0
    assert measures.percentile(values, 0.5) == 10.0


@pytest.mark.parametrize(("first", "second", "result"), [
    (True, False, False), (False, True, False), (None, True, True), (True, None, True), (None, None, None)])
def test_a_failed_probe_marks_its_minute_failed(session, first, second, result):
    measures.record_minute(session, NOW, first)
    measures.record_minute(session, NOW + timedelta(seconds=20), second)
    session.commit()
    assert session.scalar(select(UptimeMinute.api_ok)) is result


def test_uptime_counts_missing_and_failed_minutes_since_measuring_began(session):
    start = NOW.replace(second=0) - timedelta(minutes=10)
    sample(session, minutes(start, 3))                                   # up
    sample(session, minutes(start + timedelta(minutes=5), 2), api_ok=False)  # API failing
    sample(session, minutes(start + timedelta(minutes=7), 4))            # up, includes the current minute
    u = measures.uptime(session, NOW, days=30)
    assert u.since == start                       # nothing before the first sample counts as down
    assert u.expected == 10                       # the current minute is still in progress
    assert (u.up, u.no_sample, u.api_failed) == (6, 2, 2)
    assert u.share == pytest.approx(0.6)
    assert u.outages == [(start + timedelta(minutes=3), 4)]


def test_uptime_without_samples_reports_nothing(session):
    u = measures.uptime(session, NOW, days=30)
    assert u.since is None and u.share is None


def add_reminder(session, owner, created_at):
    reminder = Reminder(owner_id=owner.id, workspace_id=services.personal_workspace(session, owner).id,
                        title="Stretch", timezone="UTC", first_due_at=created_at, recurrence="daily",
                        next_due_at=None, status="active", created_at=created_at)
    session.add(reminder)
    session.flush()
    return reminder


def occur(session, reminder, scheduled, delay_seconds):
    session.add(ReminderOccurrence(id=uuid.uuid4(), reminder_id=reminder.id, owner_id=reminder.owner_id,
                                   workspace_id=reminder.workspace_id, scheduled_at=scheduled,
                                   recorded_at=scheduled + timedelta(seconds=delay_seconds),
                                   expires_at=scheduled + timedelta(hours=1)))


def test_dispatch_counts_only_occurrences_due_while_the_server_was_up(session):
    owner = make_owner(session)
    base = NOW.replace(second=0) - timedelta(hours=2)
    sample(session, minutes(base, 60))                        # up for an hour, then down ...
    sample(session, minutes(base + timedelta(minutes=90), 31))  # ... for 30 minutes, then up again
    reminder = add_reminder(session, owner, created_at=base)
    occur(session, reminder, base + timedelta(minutes=5), 10)      # on time
    occur(session, reminder, base + timedelta(minutes=10), 15)     # on time
    occur(session, reminder, base + timedelta(minutes=20), 75)     # late while up: counted against the target
    occur(session, reminder, base + timedelta(minutes=70), 1300)   # due while down: reported separately
    occur(session, reminder, base + timedelta(minutes=59), 1900)   # due just before the outage, caught up after it
    backdated = add_reminder(session, owner, created_at=base + timedelta(minutes=30))
    occur(session, backdated, base + timedelta(minutes=25), 300)   # created already overdue
    session.commit()

    d = measures.dispatch(session, owner, NOW, days=7)
    assert (d.counted, d.on_time) == (3, 2)
    assert (d.excluded_downtime, d.excluded_backdated) == (2, 1)
    assert d.worst_seconds == 75 and d.late == [(base + timedelta(minutes=20), 75)]


def test_dispatch_belongs_to_the_owner(session):
    owner = make_owner(session)
    other = make_owner(session, username="other")
    sample(session, minutes(NOW.replace(second=0) - timedelta(minutes=30), 31))
    occur(session, add_reminder(session, other, NOW - timedelta(hours=1)), NOW - timedelta(minutes=10), 5)
    session.commit()
    assert measures.dispatch(session, owner, NOW, days=7).counted == 0
    assert measures.dispatch(session, other, NOW, days=7).counted == 1


def test_voice_trials_validate_and_summarise(session):
    owner = make_owner(session)
    ws = services.personal_workspace(session, owner).id
    for bad, message in [(("fr", "3"), "English or Indonesian"), (("en", "soon"), "seconds"),
                         (("en", "0"), "more than 0"), (("en", "120"), "under 120")]:
        with pytest.raises(ValueError, match=message):
            measures.add_trial(session, owner, ws, *bad, True, "")
    with pytest.raises(ValueError, match="120 characters"):
        measures.add_trial(session, owner, ws, "en", "3", True, "x" * 121)
    trial = measures.add_trial(session, owner, ws, "id", "4,25", False, "  cuaca   hari ini ")
    assert (trial.seconds, trial.note) == (4.25, "cuaca hari ini")
    for value in range(1, 21):
        measures.add_trial(session, owner, ws, "en", str(value), True, "")
    session.commit()
    en, id_ = measures.voice(session, owner, datetime.now(UTC), days=7)
    assert (en.trials, en.p50, en.p95, en.replies_ok) == (20, 10.0, 19.0, 20)
    assert (id_.trials, id_.p95, id_.replies_ok) == (1, 4.25, 0)


def test_gates_report_pending_until_there_is_enough_data(session):
    owner = make_owner(session)
    states = {g.code: g.state for g in measures.gates(session, owner, NOW, 30)["gates"]}
    assert states == {"NFR-01": "pending", "NFR-02": "pending", "NFR-03": "pending", "NFR-04": "pending"}


def test_gates_grade_voice_and_recovery(session):
    owner = make_owner(session)
    ws = services.personal_workspace(session, owner).id
    for _ in range(20):
        measures.add_trial(session, owner, ws, "en", "3", True, "")
        measures.add_trial(session, owner, ws, "id", "6", True, "")
    measures.record_drill(session, 900, 10.0, True)
    session.commit()
    states = {g.code: g.state for g in measures.gates(session, owner, datetime.now(UTC), 30)["gates"]}
    assert states["NFR-01"] == "misses"   # Indonesian p95 is 6 s
    assert states["NFR-04"] == "meets"
    measures.record_drill(session, 900, 30.0, True)   # backup older than the 24 h RPO
    session.commit()
    assert {g.code: g.state for g in measures.gates(session, owner, datetime.now(UTC), 30)["gates"]}["NFR-04"] == "misses"
    measures.record_drill(session, 900, None, True)   # age unknown: not evidence either way
    session.commit()
    assert {g.code: g.state for g in measures.gates(session, owner, datetime.now(UTC), 30)["gates"]}["NFR-04"] == "pending"


def test_worker_tick_records_the_current_minute(session, monkeypatch):
    monkeypatch.delenv("SANDING_API_PROBE_URL", raising=False)
    worker.tick()
    assert session.scalar(select(UptimeMinute.api_ok).limit(1)) is None
    assert session.scalar(select(UptimeMinute.minute).limit(1)) is not None
    monkeypatch.setenv("SANDING_API_PROBE_URL", "http://127.0.0.1:9/readyz")  # nothing listens: the probe fails
    worker.tick()
    session.expire_all()
    assert session.scalar(select(UptimeMinute.api_ok).order_by(UptimeMinute.minute.desc()).limit(1)) is False


def test_report_text_covers_every_target(session):
    owner = make_owner(session)
    text = measures.report_text(session, owner, days=30)
    for code in ("NFR-01", "NFR-02", "NFR-03", "NFR-04"):
        assert code in text
    assert "no restore drill recorded yet" in text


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
                                                 "note": "weather", "csrf": token}, follow_redirects=False)
    assert r.status_code == 303
    r = client.post("/measurements/voice", data={"language": "en", "seconds": "-1", "csrf": token})
    assert "more than 0" in r.text
    assert client.post("/measurements/voice", data={"language": "en", "seconds": "3", "csrf": "bad"}).status_code == 403
    mine = session.scalars(select(VoiceTrial).where(VoiceTrial.owner_id == owner.id)).all()
    assert [(t.seconds, t.reply_ok, t.note) for t in mine] == [(3.2, True, "weather")]
    assert client.post(f"/measurements/voice/{foreign.id}/delete", data={"csrf": token}).status_code == 404
    assert client.post("/measurements/voice/not-a-uuid/delete", data={"csrf": token}).status_code == 404
    assert client.post(f"/measurements/voice/{mine[0].id}/delete", data={"csrf": token},
                       follow_redirects=False).status_code == 303
    session.expire_all()
    assert [t.id for t in session.scalars(select(VoiceTrial))] == [foreign.id]
    assert client.get("/measurements?days=7").status_code == 200


def test_successful_health_probes_stay_out_of_the_access_log():
    import logging

    from sanding.web.app import QuietHealthProbes

    def record(path, status):
        return logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                                 ("10.0.0.2:5000", "GET", path, "1.1", status), None)

    quiet = QuietHealthProbes()
    assert not quiet.filter(record("/readyz", 200)) and not quiet.filter(record("/healthz", 200))
    assert quiet.filter(record("/readyz", 503))        # a failing probe is still logged
    assert quiet.filter(record("/memory", 200))
    assert quiet.filter(record("/readyz?x=1", 200)) is False
