"""Owner-scoped domain operations shared by the console, worker, CLI and MCP tools."""

import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import AuditEvent, CompanionProfile, Owner, Reminder, ReminderOccurrence, Workspace
from .scheduling import cancel_pending, utcnow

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
    clean = {}
    for field in PROFILE_FIELDS:
        value = values.get(field)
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
    local = datetime.fromisoformat(value)
    if local.tzinfo is not None:
        raise ValueError("Give a local date and time without an offset.")
    return local.replace(tzinfo=ZoneInfo(tz_name)).astimezone(timezone.utc)


def _validate_reminder(title: str, notes: str, recurrence: str) -> tuple[str, str]:
    title, notes = (title or "").strip(), (notes or "").strip()
    if not 1 <= len(title) <= 200:
        raise ValueError("Title must be 1-200 characters.")
    if len(notes) > 2000:
        raise ValueError("Notes must be at most 2000 characters.")
    if recurrence not in RECURRENCES:
        raise ValueError("Unknown recurrence.")
    return title, notes


def get_reminder(session: Session, owner: Owner, reminder_id) -> Reminder:
    workspace = personal_workspace(session, owner)
    reminder = session.scalar(select(Reminder).where(Reminder.id == uuid.UUID(str(reminder_id)),
                                                     Reminder.owner_id == owner.id,
                                                     Reminder.workspace_id == workspace.id))
    if reminder is None:
        raise NotFound("Reminder not found.")
    return reminder


def create_reminder(session: Session, owner: Owner, *, title: str, notes: str, due_at: datetime, recurrence: str,
                    speak_in_quiet_hours: bool = False, now: datetime | None = None) -> Reminder:
    title, notes = _validate_reminder(title, notes, recurrence)
    if due_at <= (now or utcnow()) - timedelta(minutes=1) and recurrence == "none":
        raise ValueError("A one-time reminder must be in the future.")
    workspace = personal_workspace(session, owner)
    reminder = Reminder(owner_id=owner.id, workspace_id=workspace.id, title=title, notes=notes,
                        timezone=owner.timezone, first_due_at=due_at, next_due_at=due_at, recurrence=recurrence,
                        speak_in_quiet_hours=speak_in_quiet_hours)
    session.add(reminder)
    session.flush()
    audit(session, actor="owner", action="reminder.create", owner_id=owner.id, workspace_id=workspace.id,
          target_type="reminder", target_id=reminder.id, recurrence=recurrence)
    return reminder


def update_reminder(session: Session, owner: Owner, reminder_id, *, title: str, notes: str, due_at: datetime,
                    recurrence: str, speak_in_quiet_hours: bool) -> Reminder:
    reminder = get_reminder(session, owner, reminder_id)
    if reminder.status == "cancelled":
        raise ValueError("A cancelled reminder cannot be edited.")
    title, notes = _validate_reminder(title, notes, recurrence)
    if recurrence == "none" and due_at <= utcnow() - timedelta(minutes=1):
        raise ValueError("A one-time reminder must be in the future.")
    reminder.title, reminder.notes, reminder.recurrence = title, notes, recurrence
    reminder.speak_in_quiet_hours = speak_in_quiet_hours
    reminder.first_due_at = due_at
    reminder.next_due_at = due_at
    reminder.status = "active"
    audit(session, actor="owner", action="reminder.update", owner_id=owner.id, workspace_id=reminder.workspace_id,
          target_type="reminder", target_id=reminder.id, recurrence=recurrence)
    return reminder


def cancel_reminder(session: Session, owner: Owner, reminder_id) -> Reminder:
    reminder = get_reminder(session, owner, reminder_id)
    cancelled = cancel_pending(session, reminder)
    audit(session, actor="owner", action="reminder.cancel", owner_id=owner.id, workspace_id=reminder.workspace_id,
          target_type="reminder", target_id=reminder.id, cancelled_occurrences=cancelled)
    return reminder


def list_reminders(session: Session, owner: Owner) -> list[Reminder]:
    workspace = personal_workspace(session, owner)
    order = (Reminder.status != "active", Reminder.next_due_at.asc().nulls_last(), Reminder.created_at.desc())
    return list(session.scalars(select(Reminder).where(Reminder.owner_id == owner.id,
                                                       Reminder.workspace_id == workspace.id).order_by(*order)))


def upcoming(session: Session, owner: Owner, *, within: timedelta = timedelta(days=7), limit: int = 5,
             now: datetime | None = None) -> list[Reminder]:
    now = now or utcnow()
    workspace = personal_workspace(session, owner)
    return list(session.scalars(
        select(Reminder).where(Reminder.owner_id == owner.id, Reminder.workspace_id == workspace.id,
                               Reminder.status == "active", Reminder.next_due_at.is_not(None),
                               Reminder.next_due_at <= now + within)
        .order_by(Reminder.next_due_at).limit(limit)))


def due_now(session: Session, owner: Owner, limit: int = 10) -> list[tuple[ReminderOccurrence, Reminder]]:
    workspace = personal_workspace(session, owner)
    return list(session.execute(
        select(ReminderOccurrence, Reminder).join(Reminder, Reminder.id == ReminderOccurrence.reminder_id)
        .where(ReminderOccurrence.owner_id == owner.id, ReminderOccurrence.workspace_id == workspace.id,
               ReminderOccurrence.state == "due")
        .order_by(ReminderOccurrence.scheduled_at.desc()).limit(limit)).all())


def recent_occurrences(session: Session, owner: Owner, limit: int = 20) -> list[tuple[ReminderOccurrence, Reminder]]:
    workspace = personal_workspace(session, owner)
    return list(session.execute(
        select(ReminderOccurrence, Reminder).join(Reminder, Reminder.id == ReminderOccurrence.reminder_id)
        .where(ReminderOccurrence.owner_id == owner.id, ReminderOccurrence.workspace_id == workspace.id)
        .order_by(ReminderOccurrence.scheduled_at.desc()).limit(limit)).all())


def acknowledge(session: Session, owner: Owner, occurrence_id) -> ReminderOccurrence:
    workspace = personal_workspace(session, owner)
    occurrence = session.scalar(select(ReminderOccurrence).where(
        ReminderOccurrence.id == uuid.UUID(str(occurrence_id)), ReminderOccurrence.owner_id == owner.id,
        ReminderOccurrence.workspace_id == workspace.id))
    if occurrence is None:
        raise NotFound("Occurrence not found.")
    if occurrence.state == "due":
        occurrence.state = "acknowledged"
        occurrence.acknowledged_at = utcnow()
        audit(session, actor="owner", action="occurrence.acknowledge", owner_id=owner.id, workspace_id=workspace.id,
              target_type="occurrence", target_id=occurrence.id)
    return occurrence


def recent_audit(session: Session, owner: Owner, limit: int = 100) -> list[AuditEvent]:
    return list(session.scalars(select(AuditEvent).where(AuditEvent.owner_id == owner.id)
                                .order_by(AuditEvent.at.desc()).limit(limit)))


def last_audit(session: Session, owner: Owner, action: str) -> AuditEvent | None:
    return session.scalar(select(AuditEvent).where(AuditEvent.owner_id == owner.id, AuditEvent.action == action)
                          .order_by(AuditEvent.at.desc()).limit(1))


def count_active(session: Session, owner: Owner) -> int:
    return session.scalar(select(func.count()).select_from(Reminder).where(
        Reminder.owner_id == owner.id, Reminder.status == "active")) or 0
