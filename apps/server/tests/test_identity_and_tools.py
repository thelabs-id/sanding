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


def test_tool_returns_due_and_upcoming_without_notes(session, monkeypatch):
    monkeypatch.setattr(mcp_tools, "in_quiet_hours", lambda *a: False)
    owner = make_owner(session, robot_access=True)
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
    assert event.detail == {"argument_count": 1, "undeclared_count": 1, "due_count": 1, "upcoming_count": 1,
                            "held_for_quiet_hours": 0, "quiet_hours": False}
    assert "Take medicine" not in str(event.detail)


def test_tool_unknown_owner_is_audited(session):
    assert mcp_tools.reminders_for("nobody", [])["available"] is False
    event = session.scalars(select(AuditEvent)).one()
    assert (event.outcome, event.detail["reason"], event.owner_id) == ("denied", "no_owner_configured", None)


def test_tool_needs_recorded_approval(session):
    owner = make_owner(session)
    owner.robot_reminder_access = True  # toggled without the vendor-terms confirmation
    session.commit()
    assert mcp_tools.reminders_for("owner", [])["available"] is False


def test_tool_quiet_hours_and_private_reminders(session, monkeypatch):
    monkeypatch.setattr(mcp_tools, "in_quiet_hours", lambda *a: True)
    owner = make_owner(session, robot_access=True)
    soon = datetime.now(timezone.utc) + timedelta(hours=3)
    for title, quiet_ok, visible in (("Medicine", True, True), ("Gym", False, True), ("Therapist", True, False)):
        services.create_reminder(session, owner, title=title, notes="", recurrence="none", due_at=soon,
                                 speak_in_quiet_hours=quiet_ok, robot_visible=visible)
    session.commit()
    result = mcp_tools.reminders_for("owner", [])
    text = str(result)
    assert [u["title"] for u in result["upcoming"]] == ["Medicine"]
    assert result["held_for_quiet_hours"] == 1 and "Gym" not in text and "Therapist" not in text


def test_vendor_argument_names_are_never_stored():
    fields = mcp_tools.clean_fields({"sk12345secret": 1, "wss://evil/?token=x": 2})
    assert fields == {"argument_count": 2, "undeclared_count": 2}


def test_private_and_held_reminders_do_not_crowd_out_eligible_ones(session, monkeypatch):
    monkeypatch.setattr(mcp_tools, "in_quiet_hours", lambda *a: True)
    owner = make_owner(session, robot_access=True)
    base = datetime.now(timezone.utc) + timedelta(hours=1)
    for i in range(25):  # earlier, but private or not allowed at night
        services.create_reminder(session, owner, title=f"held {i}", notes="", recurrence="none",
                                 due_at=base + timedelta(minutes=i), robot_visible=i % 2 == 0)
    services.create_reminder(session, owner, title="Night medicine", notes="", recurrence="none",
                             due_at=base + timedelta(hours=5), speak_in_quiet_hours=True)
    session.commit()
    result = mcp_tools.reminders_for("owner", [])
    assert [u["title"] for u in result["upcoming"]] == ["Night medicine"]
    assert result["held_for_quiet_hours"] == 13  # visible ones without a quiet-hours opt-in; private not counted
