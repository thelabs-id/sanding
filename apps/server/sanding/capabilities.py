"""Capability registry, L0-L5 policy grants, bound approvals and execution (CAP-01, CAP-02, CAP-03).

Permissions are checked outside the model (P05). Every capability is deny-by-default (L0, disabled)
and scoped to an owner and workspace. External capability outputs are untrusted and never enter
durable memory automatically (CAP-01).
"""

import hashlib
import hmac
import json
import secrets
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import services, weather
from .models import CapabilityApproval, CapabilityExecution, CapabilityGrant, Owner, Workspace
from .scheduling import utcnow

GRANT_LEVELS = ("L0", "L1", "L2", "L3", "L4", "L5")
LEVEL_RANK = {level: index for index, level in enumerate(GRANT_LEVELS)}
LEVEL_LABELS = {
    "L0": "L0 · Off (conversational only)",
    "L1": "L1 · Observe (read-only)",
    "L2": "L2 · Recommend (propose only)",
    "L3": "L3 · Approval required",
    "L4": "L4 · Bounded preauthorization",
    "L5": "L5 · Authorized delegation",
}
DEFAULT_APPROVAL_TTL = timedelta(minutes=15)


@dataclass(frozen=True)
class CapabilitySpec:
    name: str
    title: str
    description: str
    risk: str
    read_only: bool
    min_execute_level: str
    max_grant_level: str
    allowed_scopes: tuple[str, ...]
    default_max_calls_per_hour: int
    timeout_seconds: float
    mcp_tool: str | None = None
    available_providers: tuple[str, ...] = ()
    default_providers: tuple[str, ...] = ()
    requires_external_terms: bool = False
    default_config: dict[str, Any] = field(default_factory=dict)


WEATHER = "weather.forecast"
REMINDER_CREATE = "reminders.create"

REGISTRY: dict[str, CapabilitySpec] = {
    WEATHER: CapabilitySpec(
        name=WEATHER,
        title="Local weather forecast",
        description="Read-only current weather and 1-3 day forecast for your configured location via public "
                    "zero-account weather APIs (Open-Meteo, optional MET Norway fallback). Never writes to memory.",
        risk="low",
        read_only=True,
        min_execute_level="L1",
        max_grant_level="L1",
        allowed_scopes=("personal",),
        default_max_calls_per_hour=30,
        timeout_seconds=8.0,
        mcp_tool="sanding_weather",
        available_providers=weather.PROVIDERS,
        default_providers=("open-meteo",),
        requires_external_terms=True,
        default_config={"location": "Jakarta", "latitude": -6.2088, "longitude": 106.8456},
    ),
    REMINDER_CREATE: CapabilitySpec(
        name=REMINDER_CREATE,
        title="Create a reminder",
        description="Creates a reminder in your personal workspace. Under L2 it only recommends; under L3 it "
                    "requires an owner-approved, single-use, argument-bound approval in the console; under L4 "
                    "it runs within the hourly call limit.",
        risk="medium",
        read_only=False,
        min_execute_level="L3",
        max_grant_level="L4",
        allowed_scopes=("personal",),
        default_max_calls_per_hour=10,
        timeout_seconds=5.0,
        mcp_tool=None,
        available_providers=(),
        default_providers=(),
        requires_external_terms=False,
        default_config={},
    ),
}


@dataclass(frozen=True)
class ExecutionResult:
    outcome: str  # ok | denied | rejected | approval_required | error
    reason: str
    provider: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    approval_id: uuid.UUID | None = None
    approval_nonce: str | None = None
    durable_memory: bool = False


class PolicyError(ValueError):
    """Raised on invalid policy configuration or approval decision."""


def get_spec(capability: str) -> CapabilitySpec | None:
    return REGISTRY.get(capability)


def canonical_json(value: dict[str, Any]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def action_hash(owner_id: uuid.UUID, workspace_id: uuid.UUID, capability: str, arguments: dict[str, Any]) -> str:
    """Canonical SHA-256 hash binding owner, workspace, capability and exact arguments (CAP-03)."""
    payload = canonical_json({
        "owner_id": str(owner_id),
        "workspace_id": str(workspace_id),
        "capability": capability,
        "arguments": arguments,
    })
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _clean_text(value: Any, *, field_name: str, max_len: int, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be text.")
    cleaned = value.strip()
    if any(ord(c) < 32 or ord(c) == 127 for c in cleaned):
        raise ValueError(f"{field_name} cannot contain control characters.")
    if not allow_empty and not cleaned:
        raise ValueError(f"{field_name} is required.")
    if len(cleaned) > max_len:
        raise ValueError(f"{field_name} must be at most {max_len} characters.")
    return cleaned


def validate_arguments(spec: CapabilitySpec, raw: dict[str, Any] | None) -> dict[str, Any]:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("Arguments must be an object.")
    if spec.name == WEATHER:
        unknown = set(raw) - {"days"}
        if unknown:
            raise ValueError("Undeclared arguments are not allowed.")
        days_raw = raw.get("days", 1)
        if isinstance(days_raw, bool) or not isinstance(days_raw, int) or not 1 <= days_raw <= 3:
            raise ValueError("days must be an integer between 1 and 3.")
        return {"days": days_raw}
    if spec.name == REMINDER_CREATE:
        unknown = set(raw) - {"title", "due_at", "recurrence", "notes"}
        if unknown:
            raise ValueError("Undeclared arguments are not allowed.")
        title = _clean_text(raw.get("title"), field_name="title", max_len=200)
        notes = _clean_text(raw.get("notes", ""), field_name="notes", max_len=2000, allow_empty=True)
        recurrence = str(raw.get("recurrence", "none")).strip()
        if recurrence not in services.RECURRENCES:
            raise ValueError("Unknown recurrence.")
        due_raw = raw.get("due_at")
        if not isinstance(due_raw, str):
            raise ValueError("due_at must be an ISO-8601 UTC timestamp.")
        try:
            parsed = datetime.fromisoformat(due_raw.replace("Z", "+00:00"))
        except ValueError as error:
            raise ValueError("due_at must be a valid ISO-8601 timestamp.") from error
        if parsed.tzinfo is None:
            raise ValueError("due_at must include a timezone offset.")
        normalized_due = parsed.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        return {"title": title, "due_at": normalized_due, "recurrence": recurrence, "notes": notes}
    raise ValueError("Unsupported capability.")


def validate_config(spec: CapabilitySpec, raw: dict[str, Any] | None) -> dict[str, Any]:
    data = dict(spec.default_config)
    if raw:
        data.update(raw)
    if spec.name == WEATHER:
        location = _clean_text(data.get("location", ""), field_name="Location", max_len=80)
        try:
            lat = float(data["latitude"])
            lon = float(data["longitude"])
        except (KeyError, TypeError, ValueError) as error:
            raise PolicyError("Latitude and longitude must be valid numbers.") from error
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            raise PolicyError("Latitude must be between -90 and 90, longitude between -180 and 180.")
        return {"location": location, "latitude": round(lat, 4), "longitude": round(lon, 4)}
    return {}


# --- Grants (CAP-01, CAP-02) ------------------------------------------------

def get_grant(session: Session, owner: Owner, workspace: Workspace, capability: str) -> CapabilityGrant | None:
    return session.scalar(select(CapabilityGrant).where(
        CapabilityGrant.owner_id == owner.id,
        CapabilityGrant.workspace_id == workspace.id,
        CapabilityGrant.capability == capability,
    ))


def list_grants(session: Session, owner: Owner, workspace: Workspace) -> dict[str, CapabilityGrant]:
    rows = session.scalars(select(CapabilityGrant).where(
        CapabilityGrant.owner_id == owner.id,
        CapabilityGrant.workspace_id == workspace.id,
    ))
    return {g.capability: g for g in rows}


def save_grant(session: Session, owner: Owner, workspace: Workspace, capability: str, *, enabled: bool,
               grant_level: str, allowed_providers: list[str] | tuple[str, ...] | None = None,
               config: dict[str, Any] | None = None, max_calls_per_hour: int | None = None,
               terms_reviewed: bool = False, fresh_auth: bool = False, actor: str = "owner") -> CapabilityGrant:
    spec = get_spec(capability)
    if spec is None:
        raise PolicyError("Unknown capability.")
    if workspace.kind not in spec.allowed_scopes:
        raise PolicyError(f"Capability {capability} is not allowed in {workspace.kind} workspaces.")
    if grant_level not in LEVEL_RANK:
        raise PolicyError("Unknown grant level.")
    if LEVEL_RANK[grant_level] > LEVEL_RANK[spec.max_grant_level]:
        raise PolicyError(f"{spec.title} supports at most {spec.max_grant_level}.")
    if enabled and grant_level == "L0":
        raise PolicyError("Choose a grant level above L0 to enable this capability.")
    if not enabled:
        grant_level = "L0"
    limit = spec.default_max_calls_per_hour if max_calls_per_hour is None else int(max_calls_per_hour)
    if not 1 <= limit <= 1000:
        raise PolicyError("Hourly limit must be between 1 and 1000.")
    providers = list(spec.default_providers if allowed_providers is None else allowed_providers)
    if any(p not in spec.available_providers for p in providers):
        raise PolicyError("One or more selected providers are not supported for this capability.")
    if enabled and spec.available_providers and not providers:
        raise PolicyError("Select at least one allowed provider.")
    # Preserve order without duplicates.
    providers = list(dict.fromkeys(providers))
    clean_cfg = validate_config(spec, config)

    services.lock_owner(session, owner)
    grant = get_grant(session, owner, workspace, capability)
    needs_approval = enabled and (grant is None or grant.approved_at is None)
    if needs_approval and not fresh_auth:
        raise PolicyError("Enabling a capability grant requires a sign-in from the last 15 minutes.")
    if needs_approval and spec.requires_external_terms and not terms_reviewed:
        raise PolicyError("Confirm that you reviewed the external data provider terms before enabling.")

    now = utcnow()
    if grant is None:
        grant = CapabilityGrant(
            owner_id=owner.id,
            workspace_id=workspace.id,
            capability=capability,
            grant_level=grant_level,
            enabled=enabled,
            approved_at=now if enabled else None,
            allowed_providers=providers,
            config=clean_cfg,
            max_calls_per_hour=limit,
        )
        session.add(grant)
    else:
        grant.enabled = enabled
        grant.grant_level = grant_level
        grant.approved_at = (grant.approved_at or now) if enabled else None
        grant.allowed_providers = providers
        grant.config = clean_cfg
        grant.max_calls_per_hour = limit
    session.flush()
    services.audit(session, actor=actor, action="capability.grant_update", owner_id=owner.id,
                   workspace_id=workspace.id, target_type="capability_grant", target_id=grant.id,
                   capability=capability, enabled=enabled, grant_level=grant_level,
                   providers=providers, max_calls_per_hour=limit)
    return grant


# --- Bound approvals (CAP-03) -----------------------------------------------

def request_approval(session: Session, owner: Owner, workspace: Workspace, capability: str,
                     arguments: dict[str, Any] | None, *, requested_by: str = "owner", reason: str = "",
                     ttl: timedelta = DEFAULT_APPROVAL_TTL, now: datetime | None = None) -> CapabilityApproval:
    spec = get_spec(capability)
    if spec is None:
        raise PolicyError("Unknown capability.")
    if workspace.kind not in spec.allowed_scopes:
        raise PolicyError("Workspace scope not allowed for this capability.")
    try:
        clean_args = validate_arguments(spec, arguments)
    except ValueError as error:
        raise PolicyError(str(error)) from error
    stamp = now or utcnow()
    approval = CapabilityApproval(
        owner_id=owner.id,
        workspace_id=workspace.id,
        capability=capability,
        arguments=clean_args,
        action_hash=action_hash(owner.id, workspace.id, capability, clean_args),
        nonce=secrets.token_urlsafe(32),
        status="pending",
        reason=(reason or "").strip()[:200],
        requested_by=requested_by[:32],
        expires_at=stamp + ttl,
    )
    session.add(approval)
    session.flush()
    services.audit(session, actor=requested_by, action="capability.approval_request", owner_id=owner.id,
                   workspace_id=workspace.id, target_type="capability_approval", target_id=approval.id,
                   capability=capability, action_hash_prefix=approval.action_hash[:12])
    return approval


def decide_approval(session: Session, owner: Owner, workspace: Workspace, approval_id: uuid.UUID, *,
                    approve: bool, fresh_auth: bool, now: datetime | None = None) -> CapabilityApproval:
    stamp = now or utcnow()
    approval = session.scalar(
        select(CapabilityApproval)
        .where(CapabilityApproval.id == approval_id, CapabilityApproval.owner_id == owner.id,
               CapabilityApproval.workspace_id == workspace.id)
        .with_for_update()
    )
    if approval is None:
        raise services.NotFound("Approval request not found.")
    if approval.status != "pending":
        raise PolicyError(f"Approval is already {approval.status}.")
    if approval.expires_at <= stamp:
        approval.status = "expired"
        approval.decided_at = stamp
        services.audit(session, actor="owner", action="capability.approval_decide", outcome="rejected",
                       owner_id=owner.id, workspace_id=workspace.id, target_type="capability_approval",
                       target_id=approval.id, capability=approval.capability, reason="expired")
        raise PolicyError("Approval request has expired.")
    if approve and not fresh_auth:
        raise PolicyError("Approving an action requires a sign-in from the last 15 minutes.")
    approval.status = "approved" if approve else "denied"
    approval.decided_at = stamp
    services.audit(session, actor="owner", action="capability.approval_decide", owner_id=owner.id,
                   workspace_id=workspace.id, target_type="capability_approval", target_id=approval.id,
                   capability=approval.capability, decision=approval.status)
    return approval


def verify_and_consume_approval(session: Session, owner: Owner, workspace: Workspace, capability: str,
                                clean_args: dict[str, Any], *, approval_id: uuid.UUID | None,
                                nonce: str | None, now: datetime | None = None) -> CapabilityApproval | None:
    """Verify exact owner, workspace, capability, arguments, nonce and expiry, then consume once."""
    if approval_id is None or not nonce:
        return None
    stamp = now or utcnow()
    approval = session.scalar(
        select(CapabilityApproval)
        .where(CapabilityApproval.id == approval_id)
        .with_for_update()
    )
    if approval is None:
        return None
    if approval.owner_id != owner.id or approval.workspace_id != workspace.id or approval.capability != capability:
        return None
    if approval.status != "approved":
        return None
    if approval.expires_at <= stamp:
        approval.status = "expired"
        return None
    if not hmac.compare_digest(approval.nonce, nonce):
        return None
    expected = action_hash(owner.id, workspace.id, capability, clean_args)
    if not hmac.compare_digest(approval.action_hash, expected):
        return None
    approval.status = "consumed"
    approval.consumed_at = stamp
    return approval


def list_approvals(session: Session, owner: Owner, workspace: Workspace, limit: int = 20) -> list[CapabilityApproval]:
    return list(session.scalars(
        select(CapabilityApproval)
        .where(CapabilityApproval.owner_id == owner.id, CapabilityApproval.workspace_id == workspace.id)
        .order_by(CapabilityApproval.created_at.desc())
        .limit(limit)
    ))


def recent_executions(session: Session, owner: Owner, workspace: Workspace, limit: int = 30) -> list[CapabilityExecution]:
    return list(session.scalars(
        select(CapabilityExecution)
        .where(CapabilityExecution.owner_id == owner.id, CapabilityExecution.workspace_id == workspace.id)
        .order_by(CapabilityExecution.created_at.desc())
        .limit(limit)
    ))


# --- Execution & server-side enforcement (CAP-01, CAP-02, CAP-03) -----------

def _record_execution(session: Session, *, owner: Owner, workspace: Workspace, capability: str, actor: str,
                      grant_level: str, provider: str, outcome: str, reason: str, duration_ms: int,
                      approval_id: uuid.UUID | None = None, audit_action: str | None = None,
                      audit_fields: dict[str, Any] | None = None) -> None:
    session.add(CapabilityExecution(
        owner_id=owner.id,
        workspace_id=workspace.id,
        capability=capability,
        actor=actor,
        grant_level=grant_level,
        provider=provider,
        outcome=outcome,
        reason=reason,
        approval_id=approval_id,
        duration_ms=max(0, duration_ms),
    ))
    spec = get_spec(capability)
    default_action = f"tool.{spec.mcp_tool or 'unknown'}" if actor == "robot_tool" and spec else f"capability.{capability}"
    if actor == "robot_tool" and not default_action.startswith("tool."):
        default_action = "tool.unknown"
    audit_outcome = "pending" if outcome == "approval_required" else outcome
    services.audit(session, actor=actor, action=audit_action or default_action, outcome=audit_outcome,
                   owner_id=owner.id, workspace_id=workspace.id, reason=reason,
                   grant_level=grant_level, provider=provider, duration_ms=max(0, duration_ms),
                   **(audit_fields or {}))


def _hourly_count(session: Session, owner: Owner, workspace: Workspace, capability: str, now: datetime) -> int:
    since = now - timedelta(hours=1)
    return int(session.scalar(
        select(func.count(CapabilityExecution.id)).where(
            CapabilityExecution.owner_id == owner.id,
            CapabilityExecution.workspace_id == workspace.id,
            CapabilityExecution.capability == capability,
            CapabilityExecution.outcome == "ok",
            CapabilityExecution.created_at >= since,
        )
    ) or 0)


def execute(session: Session, owner: Owner, workspace: Workspace, capability: str,
            arguments: dict[str, Any] | None = None, *, actor: str = "owner",
            approval_id: uuid.UUID | None = None, approval_nonce: str | None = None,
            fetcher: weather.Fetcher = weather.default_fetch, now: datetime | None = None,
            audit_fields: dict[str, Any] | None = None) -> ExecutionResult:
    """Enforce registry, scope, grant level, bound approval, rate limits and provider allowlist."""
    started = time.monotonic()
    stamp = now or utcnow()

    def elapsed() -> int:
        return int((time.monotonic() - started) * 1000)

    def record(cap: str, grant_level: str, provider: str, outcome: str, reason: str,
               aid: uuid.UUID | None = None) -> None:
        _record_execution(session, owner=owner, workspace=workspace, capability=cap, actor=actor,
                          grant_level=grant_level, provider=provider, outcome=outcome, reason=reason,
                          duration_ms=elapsed(), approval_id=aid, audit_fields=audit_fields)

    spec = get_spec(capability)
    if spec is None:
        record("unknown", "L0", "", "rejected", "unknown_capability")
        return ExecutionResult("rejected", "unknown_capability")

    if workspace.kind not in spec.allowed_scopes:
        record(spec.name, "L0", "", "denied", "scope_not_allowed")
        return ExecutionResult("denied", "scope_not_allowed")

    try:
        clean_args = validate_arguments(spec, arguments)
    except ValueError:
        record(spec.name, "L0", "", "rejected", "invalid_arguments")
        return ExecutionResult("rejected", "invalid_arguments")

    grant = get_grant(session, owner, workspace, spec.name)
    if grant is None or not grant.enabled or grant.approved_at is None or grant.grant_level == "L0":
        record(spec.name, "L0", "", "denied", "grant_disabled")
        return ExecutionResult("denied", "grant_disabled")

    level = grant.grant_level
    consumed_approval: CapabilityApproval | None = None

    if spec.read_only:
        if LEVEL_RANK[level] < LEVEL_RANK["L1"]:
            record(spec.name, level, "", "denied", "insufficient_grant")
            return ExecutionResult("denied", "insufficient_grant")
    else:
        if level == "L1":
            record(spec.name, level, "", "denied", "read_only_grant")
            return ExecutionResult("denied", "read_only_grant")
        if level == "L2":
            pending = request_approval(session, owner, workspace, spec.name, clean_args, requested_by=actor,
                                       reason="Recommended under L2 grant", now=stamp) if actor != "robot_tool" else None
            record(spec.name, level, "", "approval_required", "recommend_only", pending.id if pending else None)
            return ExecutionResult("approval_required", "recommend_only",
                                   approval_id=pending.id if pending else None,
                                   approval_nonce=pending.nonce if pending else None)
        if level == "L3":
            if approval_id is None and approval_nonce is None:
                pending = request_approval(session, owner, workspace, spec.name, clean_args, requested_by=actor,
                                           reason="Awaiting owner approval under L3 grant",
                                           now=stamp) if actor != "robot_tool" else None
                record(spec.name, level, "", "approval_required", "approval_required", pending.id if pending else None)
                return ExecutionResult("approval_required", "approval_required",
                                       approval_id=pending.id if pending else None,
                                       approval_nonce=pending.nonce if pending else None)
            consumed_approval = verify_and_consume_approval(
                session, owner, workspace, spec.name, clean_args,
                approval_id=approval_id, nonce=approval_nonce, now=stamp,
            )
            if consumed_approval is None:
                record(spec.name, level, "", "rejected", "invalid_approval")
                return ExecutionResult("rejected", "invalid_approval")

    if _hourly_count(session, owner, workspace, spec.name, stamp) >= grant.max_calls_per_hour:
        record(spec.name, level, "", "rejected", "rate_limited", consumed_approval.id if consumed_approval else None)
        return ExecutionResult("rejected", "rate_limited")

    if spec.name == WEATHER:
        try:
            cfg = validate_config(spec, grant.config)
            report = weather.fetch_weather(
                location=cfg["location"],
                latitude=cfg["latitude"],
                longitude=cfg["longitude"],
                timezone_name=owner.timezone,
                days=clean_args["days"],
                allowed_providers=grant.allowed_providers,
                timeout=spec.timeout_seconds,
                fetcher=fetcher,
            )
        except (PolicyError, weather.ProviderUnavailable):
            record(spec.name, level, "", "error", "provider_unavailable")
            return ExecutionResult("error", "provider_unavailable")
        record(spec.name, level, report.provider, "ok", "ok")
        return ExecutionResult("ok", "ok", provider=report.provider, data=report.to_dict(), durable_memory=False)

    if spec.name == REMINDER_CREATE:
        due_at = datetime.fromisoformat(clean_args["due_at"].replace("Z", "+00:00"))
        try:
            reminder = services.create_reminder(
                session, owner, title=clean_args["title"], notes=clean_args["notes"],
                due_at=due_at, recurrence=clean_args["recurrence"], now=stamp,
            )
        except ValueError:
            record(spec.name, level, "local", "rejected", "invalid_arguments",
                   consumed_approval.id if consumed_approval else None)
            return ExecutionResult("rejected", "invalid_arguments")
        record(spec.name, level, "local", "ok", "ok", consumed_approval.id if consumed_approval else None)
        return ExecutionResult(
            "ok", "ok", provider="local",
            data={"reminder_id": str(reminder.id), "title": reminder.title, "due_at": clean_args["due_at"]},
            approval_id=consumed_approval.id if consumed_approval else None,
            durable_memory=False,
        )

    return ExecutionResult("error", "unhandled_capability")
