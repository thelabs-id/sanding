"""Owner-scoped domain operations shared by the console, worker, CLI and MCP tools."""

import uuid
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .models import AuditEvent, CompanionProfile, Owner, Reminder, ReminderOccurrence, Workspace
from .scheduling import cancel_open_occurrences, cancel_pending, utcnow

PROFILE_FIELDS = ("name", "locale", "voice_ref", "tone", "humor", "curiosity", "formality", "verbosity", "proactivity")
SCALE_FIELDS = ("humor", "curiosity", "formality", "verbosity", "proactivity")
RECURRENCES = ("none", "daily", "weekdays", "weekly")


class NotFound(LookupError):
    pass


def audit(session: Session, *, actor: str, action: str, outcome: str = "ok", owner_id=None, workspace_id=None,
          target_type: str = "", target_id="", **detail) -> None:
    session.add(AuditEvent(actor=actor, action=action, outcome=outcome, owner_id=owner_id, workspace_id=workspace_id,
                           target_type=target_type, target_id=str(target_id or ""), detail=detail))


def check_timezone(name: str) -> str:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise ValueError(f"Unknown timezone: {name}") from error
    return name


def personal_workspace(session: Session, owner: Owner) -> Workspace:
    workspace = session.scalar(select(Workspace).where(Workspace.owner_id == owner.id, Workspace.kind == "personal"))
    if workspace is None:
        raise NotFound("Owner has no personal workspace.")
    return workspace


def create_owner(session: Session, username: str, password_hash: str, totp_secret_enc: str, timezone_name: str) -> Owner:
    owner = Owner(username=username, password_hash=password_hash, totp_secret_enc=totp_secret_enc,
                  timezone=check_timezone(timezone_name))
    session.add(owner)
    session.flush()
    workspace = Workspace(owner_id=owner.id, name="Personal", kind="personal")
    session.add(workspace)
    session.flush()
    session.add(CompanionProfile(owner_id=owner.id, workspace_id=workspace.id, version=1, name="Sanding",
                                 locale="en", note="Initial profile"))
    audit(session, actor="system", action="owner.create", owner_id=owner.id, workspace_id=workspace.id,
          target_type="owner", target_id=owner.id)
    return owner


def lock_owner(session: Session, owner: Owner) -> None:
    """Serialize per-owner changes (profile versions) with a row lock until commit."""
    session.execute(select(Owner.id).where(Owner.id == owner.id).with_for_update())


# --- Identity (ID-01) -------------------------------------------------------

def active_profile(session: Session, owner: Owner) -> CompanionProfile:
    profile = session.scalar(select(CompanionProfile).where(CompanionProfile.owner_id == owner.id)
                             .order_by(CompanionProfile.version.desc()).limit(1))
    if profile is None:
        raise NotFound("Owner has no companion profile.")
    return profile


def profile_history(session: Session, owner: Owner, limit: int = 20) -> list[CompanionProfile]:
    return list(session.scalars(select(CompanionProfile).where(CompanionProfile.owner_id == owner.id)
                                .order_by(CompanionProfile.version.desc()).limit(limit)))


def save_profile(session: Session, owner: Owner, values: dict, note: str, actor: str = "owner") -> CompanionProfile:
    clean: dict[str, Any] = {}
    for field in PROFILE_FIELDS:
        value: Any = values.get(field)
        if field in SCALE_FIELDS:
            value = int(value)
            if not 0 <= value <= 100:
                raise ValueError(f"{field} must be between 0 and 100.")
        else:
            value = str(value or "").strip()
        clean[field] = value
    if not clean["name"] or len(clean["name"]) > 64:
        raise ValueError("Name must be 1-64 characters.")
    if clean["locale"] not in ("en", "id"):
        raise ValueError("Locale must be en or id.")
    lock_owner(session, owner)
    current = active_profile(session, owner)
    profile = CompanionProfile(owner_id=owner.id, workspace_id=current.workspace_id, version=current.version + 1,
                               note=note[:200], **clean)
    session.add(profile)
    session.flush()
    audit(session, actor=actor, action="identity.update", owner_id=owner.id, workspace_id=current.workspace_id,
          target_type="companion_profile", target_id=profile.id, version=profile.version)
    return profile


def rollback_profile(session: Session, owner: Owner, version: int) -> CompanionProfile:
    old = session.scalar(select(CompanionProfile).where(CompanionProfile.owner_id == owner.id,
                                                        CompanionProfile.version == version))
    if old is None:
        raise NotFound("Profile version not found.")
    values = {field: getattr(old, field) for field in PROFILE_FIELDS}
    return save_profile(session, owner, values, note=f"Rollback to version {version}")


# --- Reminders (TASK-01) ----------------------------------------------------

def parse_local(value: str, tz_name: str) -> datetime:
    """Parse an HTML datetime-local value in the given timezone to UTC."""
    return parse_local_with_wall(value, tz_name)[0]


def parse_local_with_wall(value: str, tz_name: str) -> tuple[datetime, time]:
    """UTC instant plus the wall-clock time exactly as typed (which may fall in a DST gap)."""
    local = datetime.fromisoformat(value)
    if local.tzinfo is not None:
        raise ValueError("Give a local date and time without an offset.")
    return local.replace(tzinfo=ZoneInfo(tz_name)).astimezone(UTC), local.time()


EARLIEST, LATEST = datetime(2000, 1, 1, tzinfo=UTC), datetime(2100, 1, 1, tzinfo=UTC)


def _validate_due(due_at: datetime) -> None:
    if not EARLIEST <= due_at < LATEST:
        raise ValueError("Choose a date between 2000 and 2099.")


def _validate_reminder(title: str, notes: str, recurrence: str) -> tuple[str, str]:
    title, notes = (title or "").strip(), (notes or "").strip()
    if not 1 <= len(title) <= 200:
        raise ValueError("Title must be 1-200 characters.")
    if len(notes) > 2000:
        raise ValueError("Notes must be at most 2000 characters.")
    if recurrence not in RECURRENCES:
        raise ValueError("Unknown recurrence.")
    return title, notes


def get_reminder(session: Session, owner: Owner, reminder_id, lock: bool = False) -> Reminder:
    workspace = personal_workspace(session, owner)
    query = select(Reminder).where(Reminder.id == uuid.UUID(str(reminder_id)), Reminder.owner_id == owner.id,
                                   Reminder.workspace_id == workspace.id)
    if lock:  # serialize edit, cancel and the scheduler on this reminder
        query = query.with_for_update().execution_options(populate_existing=True)
    reminder = session.scalar(query)
    if reminder is None:
        raise NotFound("Reminder not found.")
    return reminder


def create_reminder(session: Session, owner: Owner, *, title: str, notes: str, due_at: datetime, recurrence: str,
                    speak_in_quiet_hours: bool = False, robot_visible: bool = True,
                    wall: time | None = None, now: datetime | None = None) -> Reminder:
    title, notes = _validate_reminder(title, notes, recurrence)
    _validate_due(due_at)
    if due_at <= (now or utcnow()) - timedelta(minutes=1) and recurrence == "none":
        raise ValueError("A one-time reminder must be in the future.")
    workspace = personal_workspace(session, owner)
    reminder = Reminder(owner_id=owner.id, workspace_id=workspace.id, title=title, notes=notes,
                        timezone=owner.timezone, first_due_at=due_at, next_due_at=due_at, recurrence=recurrence,
                        speak_in_quiet_hours=speak_in_quiet_hours, robot_visible=robot_visible,
                        anchor_time=wall, schedule_since=now or utcnow())
    session.add(reminder)
    session.flush()
    audit(session, actor="owner", action="reminder.create", owner_id=owner.id, workspace_id=workspace.id,
          target_type="reminder", target_id=reminder.id, recurrence=recurrence)
    return reminder


def update_reminder(session: Session, owner: Owner, reminder_id, *, title: str, notes: str, due_at: datetime,
                    recurrence: str, speak_in_quiet_hours: bool, robot_visible: bool = True,
                    wall: time | None = None, schedule_untouched: bool = False) -> Reminder:
    """Edit and, if the schedule changed, reschedule.

    Due occurrences are cancelled only when the schedule changes, and never the one at the
    submitted instant: a stale form that re-submits a time that has just fired keeps that
    occurrence instead of cancelling it and having the scheduler skip its replacement.
    """
    reminder = get_reminder(session, owner, reminder_id, lock=True)
    if reminder.status == "cancelled":
        raise ValueError("A cancelled reminder cannot be edited.")
    title, notes = _validate_reminder(title, notes, recurrence)
    from .scheduling import wall_time
    same_rules = reminder.status == "active" and recurrence == reminder.recurrence and reminder.timezone == owner.timezone
    unchanged = same_rules and (schedule_untouched or (due_at == reminder.next_due_at
                                                       and (wall is None or wall == wall_time(reminder))))
    if not unchanged:
        _validate_due(due_at)
    if not unchanged and recurrence == "none" and due_at <= utcnow() - timedelta(minutes=1):
        raise ValueError("A one-time reminder must be in the future.")
    if not unchanged:
        from .measures import preserve_overdue

        preserve_overdue(session, reminder, utcnow())  # before the cursor, the only trace of its misses, moves
    superseded = 0 if unchanged else cancel_open_occurrences(session, reminder, keep_at=due_at)
    reminder.title, reminder.notes = title, notes
    reminder.speak_in_quiet_hours, reminder.robot_visible = speak_in_quiet_hours, robot_visible
    if not unchanged:
        # The form is shown and parsed in the owner's current timezone, so the schedule follows it.
        reminder.recurrence, reminder.timezone = recurrence, owner.timezone
        reminder.first_due_at = reminder.next_due_at = due_at
        reminder.anchor_time = wall
        reminder.schedule_since = utcnow()
        reminder.status = "active"
    audit(session, actor="owner", action="reminder.update", owner_id=owner.id, workspace_id=reminder.workspace_id,
          target_type="reminder", target_id=reminder.id, recurrence=recurrence, rescheduled=not unchanged,
          superseded_occurrences=superseded)
    return reminder


def cancel_reminder(session: Session, owner: Owner, reminder_id) -> Reminder:
    reminder = get_reminder(session, owner, reminder_id, lock=True)
    if reminder.status == "cancelled":
        return reminder
    cancelled = cancel_pending(session, reminder)
    audit(session, actor="owner", action="reminder.cancel", owner_id=owner.id, workspace_id=reminder.workspace_id,
          target_type="reminder", target_id=reminder.id, cancelled_occurrences=cancelled)
    return reminder


def list_reminders(session: Session, owner: Owner) -> list[Reminder]:
    workspace = personal_workspace(session, owner)
    order = (Reminder.status != "active", Reminder.next_due_at.asc().nulls_last(), Reminder.created_at.desc())
    return list(session.scalars(select(Reminder).where(Reminder.owner_id == owner.id,
                                                       Reminder.workspace_id == workspace.id).order_by(*order)))


def _upcoming_query(owner: Owner, workspace: Workspace, now: datetime, within: timedelta, *extra):
    return select(Reminder).where(Reminder.owner_id == owner.id, Reminder.workspace_id == workspace.id,
                                  Reminder.status == "active", Reminder.next_due_at.is_not(None),
                                  Reminder.next_due_at > now, Reminder.next_due_at <= now + within, *extra)


def upcoming(session: Session, owner: Owner, *, within: timedelta = timedelta(days=7), limit: int = 5,
             now: datetime | None = None, where: tuple = (), options: tuple = ()) -> list[Reminder]:
    now = now or utcnow()
    workspace = personal_workspace(session, owner)
    return list(session.scalars(_upcoming_query(owner, workspace, now, within, *where)
                                .order_by(Reminder.next_due_at).limit(limit).options(*options)))


def count_upcoming(session: Session, owner: Owner, *, within: timedelta, now: datetime, where: tuple = ()) -> int:
    workspace = personal_workspace(session, owner)
    query = _upcoming_query(owner, workspace, now, within, *where).with_only_columns(func.count())
    return session.scalar(query.order_by(None)) or 0


def _due_query(owner: Owner, workspace: Workspace, now: datetime, *extra):
    return (select(ReminderOccurrence, Reminder).join(Reminder, Reminder.id == ReminderOccurrence.reminder_id)
            .where(ReminderOccurrence.owner_id == owner.id, ReminderOccurrence.workspace_id == workspace.id,
                   ReminderOccurrence.state == "due", ReminderOccurrence.expires_at > now, *extra))


def due_now(session: Session, owner: Owner, limit: int = 10, now: datetime | None = None,
            where: tuple = (), options: tuple = ()) -> list[tuple[ReminderOccurrence, Reminder]]:
    """Occurrences that are due and still current, even if the worker has not expired them yet."""
    now = now or utcnow()
    workspace = personal_workspace(session, owner)
    return list(session.execute(_due_query(owner, workspace, now, *where)
                                .order_by(ReminderOccurrence.scheduled_at.desc()).limit(limit).options(*options)).all())


def count_due(session: Session, owner: Owner, *, now: datetime, where: tuple = ()) -> int:
    workspace = personal_workspace(session, owner)
    query = _due_query(owner, workspace, now, *where).with_only_columns(func.count())
    return session.scalar(query.order_by(None)) or 0


def recent_occurrences(session: Session, owner: Owner, limit: int = 20) -> list[tuple[ReminderOccurrence, Reminder]]:
    workspace = personal_workspace(session, owner)
    return list(session.execute(
        select(ReminderOccurrence, Reminder).join(Reminder, Reminder.id == ReminderOccurrence.reminder_id)
        .where(ReminderOccurrence.owner_id == owner.id, ReminderOccurrence.workspace_id == workspace.id)
        .order_by(ReminderOccurrence.scheduled_at.desc()).limit(limit)).all())


def acknowledge(session: Session, owner: Owner, occurrence_id) -> bool:
    """Mark a current due occurrence acknowledged. Returns False if it is no longer due."""
    workspace = personal_workspace(session, owner)
    now = utcnow()
    scope = (ReminderOccurrence.id == uuid.UUID(str(occurrence_id)), ReminderOccurrence.owner_id == owner.id,
             ReminderOccurrence.workspace_id == workspace.id)
    if session.scalar(select(ReminderOccurrence.id).where(*scope)) is None:
        raise NotFound("Occurrence not found.")
    # One conditional UPDATE: never overwrites a concurrent expiry, cancellation or acknowledgment.
    changed = session.execute(
        update(ReminderOccurrence)
        .where(*scope, ReminderOccurrence.state == "due", ReminderOccurrence.expires_at > now)
        .values(state="acknowledged", acknowledged_at=now)
        .returning(ReminderOccurrence.id)).first()
    if changed:
        audit(session, actor="owner", action="occurrence.acknowledge", owner_id=owner.id, workspace_id=workspace.id,
              target_type="occurrence", target_id=changed[0])
    return changed is not None


def recent_audit(session: Session, owner: Owner, limit: int = 100) -> list[AuditEvent]:
    return list(session.scalars(select(AuditEvent).where(AuditEvent.owner_id == owner.id)
                                .order_by(AuditEvent.at.desc()).limit(limit)))


def last_audit(session: Session, owner: Owner, action: str) -> AuditEvent | None:
    return session.scalar(select(AuditEvent).where(AuditEvent.owner_id == owner.id, AuditEvent.action == action)
                          .order_by(AuditEvent.at.desc()).limit(1))


def count_active(session: Session, owner: Owner) -> int:
    return session.scalar(select(func.count()).select_from(Reminder).where(
        Reminder.owner_id == owner.id, Reminder.status == "active")) or 0
