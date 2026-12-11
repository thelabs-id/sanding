from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from sanding import mcp_tools, scheduling, services
from sanding.models import AuditEvent

from .conftest import make_owner


def test_profile_versions_and_rollback(session):
    owner = make_owner(session)
    assert services.active_profile(session, owner).version == 1
    values = {f: getattr(services.active_profile(session, owner), f) for f in services.PROFILE_FIELDS}
    services.save_profile(session, owner, {**values, "name": "Ayu", "locale": "id"}, note="rename")
    assert services.active_profile(session, owner).name == "Ayu"
    restored = services.rollback_profile(session, owner, 1)
    assert restored.version == 3 and restored.name == "Sanding" and restored.locale == "en"


def test_profile_rejects_out_of_range(session):
    owner = make_owner(session)
    values = {f: getattr(services.active_profile(session, owner), f) for f in services.PROFILE_FIELDS}
    for bad in ({"humor": 101}, {"locale": "fr"}, {"name": ""}):
        try:
            services.save_profile(session, owner, {**values, **bad}, note="")
            raise AssertionError(f"accepted {bad}")
        except ValueError:
            pass


def test_tool_denied_until_owner_enables_access(session):
    owner = make_owner(session)
    services.create_reminder(session, owner, title="Pay rent", notes="secret note", recurrence="none",
                             due_at=datetime.now(timezone.utc) + timedelta(hours=2))
    session.commit()
    result = mcp_tools.reminders_for("owner", [])
    assert result["available"] is False and "Pay rent" not in str(result)
    event = session.scalar(select(AuditEvent).where(AuditEvent.action == "tool.sanding_reminders"))
    assert event.outcome == "denied"


def test_tool_returns_due_and_upcoming_without_notes(session):
    owner = make_owner(session)
    owner.robot_reminder_access = True
    now = datetime.now(timezone.utc)
    services.create_reminder(session, owner, title="Take medicine", notes="private detail", recurrence="none",
                             due_at=now - timedelta(seconds=30), now=now - timedelta(minutes=5))
    services.create_reminder(session, owner, title="Dentist", notes="", recurrence="none",
                             due_at=now + timedelta(days=2))
    session.commit()
    scheduling.record_due(session)
    session.commit()
    result = mcp_tools.reminders_for("owner", ["query"])
    assert result["available"] is True
    assert [d["title"] for d in result["due_now"]] == ["Take medicine"]
    assert [u["title"] for u in result["upcoming"]] == ["Dentist"]
    assert "private detail" not in str(result)
    session.expire_all()
    event = session.scalars(select(AuditEvent).where(AuditEvent.action == "tool.sanding_reminders")).one()
    assert event.detail == {"argument_fields": ["query"], "due_count": 1, "upcoming_count": 1}
    assert "Take medicine" not in str(event.detail)


def test_tool_unknown_owner():
    assert mcp_tools.reminders_for("nobody", [])["available"] is False
