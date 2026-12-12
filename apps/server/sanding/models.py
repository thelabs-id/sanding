"""Durable records. Every owner-data row carries owner_id and workspace_id (WS-01)."""

import uuid
from datetime import datetime, time

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Time,
    UniqueConstraint,
    func,
)
from sqlalchemy import text as sa_text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


def _id():
    return mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)


def _created():
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


def _updated():
    return mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class Owner(Base):
    __tablename__ = "owners"

    id: Mapped[uuid.UUID] = _id()
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    # Deferred: loaded only when used (sign-in, credential changes), so ordinary owner queries work
    # for the robot tools' database role, which cannot read these columns (dbroles.py).
    password_hash: Mapped[str] = mapped_column(Text, nullable=False, deferred=True)
    totp_secret_enc: Mapped[str] = mapped_column(Text, nullable=False, deferred=True)
    totp_last_step: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), default="Asia/Jakarta", nullable=False)
    quiet_start: Mapped[time] = mapped_column(Time, default=time(22, 0), nullable=False)
    quiet_end: Mapped[time] = mapped_column(Time, default=time(7, 0), nullable=False)
    robot_reminder_access: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # When the owner confirmed reviewing the vendor's data terms before enabling robot access (SECURITY.md).
    robot_access_approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Separate consent for preferences: reminder approval does not cover memory (SECURITY.md, CAP-01).
    robot_memory_access: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    robot_memory_approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Bumped on logout, password change and MFA reset; sessions carrying an older epoch are rejected.
    session_epoch: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    failed_logins: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()


class Workspace(Base):
    __tablename__ = "workspaces"
    __table_args__ = (UniqueConstraint("owner_id", "name"),)

    id: Mapped[uuid.UUID] = _id()
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("owners.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), default="personal", nullable=False)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()


class CompanionProfile(Base):
    """Versioned identity presentation settings (ID-01). Never permissions."""

    __tablename__ = "companion_profiles"
    __table_args__ = (
        UniqueConstraint("owner_id", "version"),
        CheckConstraint("locale in ('en', 'id')", name="locale_supported"),
    )

    id: Mapped[uuid.UUID] = _id()
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("owners.id", ondelete="CASCADE"), nullable=False)
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    locale: Mapped[str] = mapped_column(String(8), nullable=False)
    voice_ref: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    tone: Mapped[str] = mapped_column(String(64), default="warm", nullable=False)
    humor: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    curiosity: Mapped[int] = mapped_column(Integer, default=50, nullable=False)
    formality: Mapped[int] = mapped_column(Integer, default=40, nullable=False)
    verbosity: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    proactivity: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    note: Mapped[str] = mapped_column(String(200), default="", nullable=False)
    created_at: Mapped[datetime] = _created()


class Reminder(Base):
    __tablename__ = "reminders"
    __table_args__ = (
        CheckConstraint("recurrence in ('none', 'daily', 'weekdays', 'weekly')", name="recurrence_known"),
        CheckConstraint("status in ('active', 'completed', 'cancelled')", name="status_known"),
    )

    id: Mapped[uuid.UUID] = _id()
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("owners.id", ondelete="CASCADE"), nullable=False, index=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    notes: Mapped[str] = mapped_column(Text, default="", nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    first_due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # The local time of day the owner typed. Kept separately because a time inside a DST gap
    # cannot be recovered from the normalized UTC instant.
    anchor_time: Mapped[time | None] = mapped_column(Time)
    recurrence: Mapped[str] = mapped_column(String(16), default="none", nullable=False)
    next_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    speak_in_quiet_hours: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Whether the robot tool may return this reminder's title and time to the vendor agent.
    robot_visible: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true", nullable=False)
    # When the current schedule took effect (creation, or the last edit that changed it). Due
    # instants before it were never owed to the owner: NFR-02 does not count them.
    schedule_since: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                     nullable=False)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()


class ReminderOccurrence(Base):
    """One due instance. The id is derived from reminder id and scheduled UTC instant."""

    __tablename__ = "reminder_occurrences"
    __table_args__ = (
        UniqueConstraint("reminder_id", "scheduled_at"),
        CheckConstraint("state in ('due', 'acknowledged', 'expired', 'cancelled')", name="state_known"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    reminder_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("reminders.id", ondelete="CASCADE"), nullable=False)
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("owners.id", ondelete="CASCADE"), nullable=False, index=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    state: Mapped[str] = mapped_column(String(16), default="due", nullable=False)
    in_quiet_hours: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Factory route: Sanding cannot push speech, so dispatch and playback stay 'none' (ADR 0001).
    dispatch_state: Mapped[str] = mapped_column(String(16), default="none", nullable=False)
    playback_state: Mapped[str] = mapped_column(String(16), default="none", nullable=False)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Recorded for an instant before its schedule took effect (a past start date): not a
    # dispatch obligation. Fixed when recorded, so a later edit cannot reclassify it.
    catch_up: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()


class Memory(Base):
    """Owner memory (MEMORY.md). R1 keeps explicit preferences only (MEM-01).

    Status 'candidate' means waiting for the owner: proposed by the robot, or flagged after a restore
    because the ledger shows a newer edit. Only 'active' memories are ever retrieved. The text never
    goes to audit events or logs.
    """

    __tablename__ = "memories"
    __table_args__ = (
        CheckConstraint("kind in ('preference')", name="kind_known"),
        CheckConstraint("status in ('candidate', 'active')", name="status_known"),
        CheckConstraint("source_type in ('console', 'robot')", name="source_known"),
        Index("uq_memories_owner_text", "owner_id", "workspace_id", func.lower(sa_text("text")), unique=True),
    )

    id: Mapped[uuid.UUID] = _id()
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("owners.id", ondelete="CASCADE"), nullable=False, index=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), default="preference", nullable=False)
    text: Mapped[str] = mapped_column(String(280), nullable=False)
    source_type: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    review_reason: Mapped[str] = mapped_column(String(16), default="", nullable=False)
    robot_visible: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true", nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    # Random id of the latest edit, recorded in the deletion ledger; never reused (MEMORY.md).
    revision: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), default=uuid.uuid4, nullable=False)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()


class AuditEvent(Base):
    """Redacted audit trail: no secrets, prompts, transcripts or reminder text."""

    __tablename__ = "audit_events"

    id: Mapped[uuid.UUID] = _id()
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("owners.id", ondelete="SET NULL"), index=True)
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("workspaces.id", ondelete="SET NULL"))
    actor: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    target_type: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    target_id: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    detail: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)


class MemorySuggestion(Base):
    """A robot suggestion waiting to be filed (dbroles.py, sanding_robot_suggest). The worker turns it
    into a candidate in its own transaction, so the robot's transaction looks the same whether the
    text was new or matched a memory the robot may not see."""

    __tablename__ = "memory_suggestions"

    id: Mapped[uuid.UUID] = _id()
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("owners.id", ondelete="CASCADE"), nullable=False, index=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    text: Mapped[str] = mapped_column(String(280), nullable=False)
    consent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)  # the approval it was made under
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Heartbeat(Base):
    """Liveness of background processes (worker, MCP connector)."""

    __tablename__ = "heartbeats"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    beat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    info: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)


class UptimeMinute(Base):
    """One row per minute of runtime evidence (NFR-03).

    scheduler_ok: the worker's scheduler tick ran in this minute. A minute with no row, or
    without a tick, is a minute in which the worker, the database or the whole VPS was down.
    api_ok: the worker's separate probe of the API's /readyz started in this minute and passed
    (True) or failed (False); None when no probe ran. Public reachability (Caddy, DNS, TLS) is
    not covered and needs an external monitor.
    """

    __tablename__ = "uptime_minutes"

    minute: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    scheduler_ok: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    api_ok: Mapped[bool | None] = mapped_column(Boolean)


class VoiceTrial(Base):
    """A hand-timed voice turn on the real device (NFR-01). No transcript is stored.

    seconds: end of utterance to the first substantive audible reply; None when no reply came.
    feedback_seconds: activation to the device's local feedback (listening cue), when timed.
    """

    __tablename__ = "voice_trials"
    __table_args__ = (
        CheckConstraint("language in ('en', 'id')", name="language_known"),
        CheckConstraint("seconds is null or (seconds > 0 and seconds < 120)", name="seconds_range"),
        CheckConstraint("feedback_seconds is null or (feedback_seconds > 0 and feedback_seconds < 120)",
                        name="feedback_range"),
        CheckConstraint("seconds is not null or not reply_ok", name="no_reply_not_ok"),
    )

    id: Mapped[uuid.UUID] = _id()
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("owners.id", ondelete="CASCADE"), nullable=False, index=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    language: Mapped[str] = mapped_column(String(2), nullable=False)
    seconds: Mapped[float | None] = mapped_column(Float)
    feedback_seconds: Mapped[float | None] = mapped_column(Float)
    reply_ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    note: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    created_at: Mapped[datetime] = _created()


class MissedDispatch(Base):
    """A due instant that was never recorded and whose reminder was then cancelled or rescheduled (NFR-02).

    The reminder's cursor is the only trace of an unrecorded instant; this keeps the miss in the
    measurement when the owner cleans up a stuck reminder.
    """

    __tablename__ = "missed_dispatches"
    __table_args__ = (UniqueConstraint("reminder_id", "scheduled_at", name="uq_missed_dispatch"),)

    id: Mapped[uuid.UUID] = _id()
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("owners.id", ondelete="CASCADE"), nullable=False, index=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    reminder_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("reminders.id", ondelete="SET NULL"))
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    abandoned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class CapabilityGrant(Base):
    """Per-capability, workspace-scoped policy grant (CAP-01, CAP-02). Deny by default (L0, disabled)."""

    __tablename__ = "capability_grants"
    __table_args__ = (
        UniqueConstraint("owner_id", "workspace_id", "capability", name="uq_capability_grant"),
        CheckConstraint("grant_level in ('L0', 'L1', 'L2', 'L3', 'L4', 'L5')", name="grant_level_known"),
        CheckConstraint("max_calls_per_hour between 1 and 1000", name="max_calls_per_hour_range"),
    )

    id: Mapped[uuid.UUID] = _id()
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("owners.id", ondelete="CASCADE"), nullable=False, index=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    capability: Mapped[str] = mapped_column(String(64), nullable=False)
    grant_level: Mapped[str] = mapped_column(String(8), default="L0", server_default="L0", nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    allowed_providers: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    config: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    max_calls_per_hour: Mapped[int] = mapped_column(Integer, default=30, server_default="30", nullable=False)
    # Random id bumped on every grant edit/revocation so in-flight weather admissions cannot survive a change.
    revision: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), default=uuid.uuid4, nullable=False)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()


class CapabilityApproval(Base):
    """Single-use owner approval bound to exact owner, workspace, capability and arguments (CAP-03)."""

    __tablename__ = "capability_approvals"
    __table_args__ = (
        CheckConstraint("status in ('pending', 'approved', 'denied', 'consumed', 'expired')",
                        name="approval_status_known"),
    )

    id: Mapped[uuid.UUID] = _id()
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("owners.id", ondelete="CASCADE"), nullable=False, index=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    capability: Mapped[str] = mapped_column(String(64), nullable=False)
    arguments: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    action_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    nonce: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending", nullable=False)
    reason: Mapped[str] = mapped_column(String(200), default="", nullable=False)
    requested_by: Mapped[str] = mapped_column(String(32), default="owner", nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()


class CapabilityExecution(Base):
    """Redacted durable execution record for capability invocations (CAP-01, UI-02)."""

    __tablename__ = "capability_executions"
    __table_args__ = (
        CheckConstraint("outcome in ('pending', 'ok', 'denied', 'rejected', 'approval_required', 'error')",
                        name="execution_outcome_known"),
    )

    id: Mapped[uuid.UUID] = _id()
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("owners.id", ondelete="CASCADE"), nullable=False, index=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    capability: Mapped[str] = mapped_column(String(64), nullable=False)
    actor: Mapped[str] = mapped_column(String(32), nullable=False)
    grant_level: Mapped[str] = mapped_column(String(8), default="L0", nullable=False)
    provider: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    outcome: Mapped[str] = mapped_column(String(24), nullable=False)
    reason: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    approval_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("capability_approvals.id", ondelete="SET NULL"))
    duration_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                 nullable=False, index=True)
