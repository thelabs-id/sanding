"""Capability registry, L0-L5 policy grants, bound approvals and execution (CAP-01, CAP-02, CAP-03).

Permissions are checked outside the model (P05). Every capability is deny-by-default (L0, disabled)
and scoped to an owner and workspace. External capability outputs are untrusted and never enter
durable memory automatically (CAP-01).

Lock ordering invariant: `owners` is ALWAYS locked before `capability_grants`, which is ALWAYS locked
before `capability_approvals`. For external HTTP capabilities (`weather.forecast`, `web.search`),
admission reserves a quota slot in a short transaction, DNS/TLS connection setup and HTTP response
reads run outside any database transaction, and only the brief HTTP request-write step
(`conn.request()`) runs inside `_capability_dispatch_guard` (`owners FOR SHARE` on the console path
to serialize `session_epoch` changes, `owners FOR KEY SHARE` on the robot path, followed by
`capability_grants FOR SHARE`).
"""

import contextlib
import hashlib
import hmac
import json
import secrets
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy import text as sa_text
from sqlalchemy.orm import Session

from . import search, services, weather
from .config import settings
from .db import session_scope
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
WEB_SEARCH = "web.search"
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
    WEB_SEARCH: CapabilitySpec(
        name=WEB_SEARCH,
        title="Web search",
        description="Read-only web search returning titles, URLs and concise snippets via self-hosted "
                    "SearXNG (which forwards queries to upstream engines) and optional Jina AI Search "
                    "(s.jina.ai) fallback. Never writes to memory.",
        risk="low",
        read_only=True,
        min_execute_level="L1",
        max_grant_level="L1",
        allowed_scopes=("personal",),
        default_max_calls_per_hour=20,
        timeout_seconds=12.0,
        mcp_tool="sanding_search",
        available_providers=search.PROVIDERS,
        default_providers=("searxng",),
        requires_external_terms=True,
        default_config={"max_results": search.DEFAULT_MAX_RESULTS},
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


@dataclass(frozen=True)
class WeatherAdmission:
    execution_id: uuid.UUID
    grant_revision: uuid.UUID
    grant_level: str
    allowed_providers: tuple[str, ...]
    location: str
    latitude: float
    longitude: float
    timezone: str
    days: int
    timeout_seconds: float
    started_monotonic: float


@dataclass(frozen=True)
class SearchAdmission:
    execution_id: uuid.UUID
    grant_revision: uuid.UUID
    grant_level: str
    allowed_providers: tuple[str, ...]
    query: str
    max_results: int
    timeout_seconds: float
    started_monotonic: float


class PolicyError(ValueError):
    """Raised on invalid policy configuration or approval decision."""


class _InvalidApproval(Exception):
    pass


class _ExpiredApproval(Exception):
    def __init__(self, approval_id: uuid.UUID):
        super().__init__("expired")
        self.approval_id = approval_id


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
    if spec.name == WEB_SEARCH:
        unknown = set(raw) - {"query", "max_results"}
        if unknown:
            raise ValueError("Undeclared arguments are not allowed.")
        query = _clean_text(raw.get("query"), field_name="query", max_len=200)
        out: dict[str, Any] = {"query": query}
        if raw.get("max_results") is not None:
            mr = raw["max_results"]
            if isinstance(mr, bool) or not isinstance(mr, int) or not 1 <= mr <= search.MAX_RESULTS_CAP:
                raise ValueError(f"max_results must be an integer between 1 and {search.MAX_RESULTS_CAP}.")
            out["max_results"] = mr
        return out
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
    if spec.name == WEB_SEARCH:
        raw_max = data.get("max_results", search.DEFAULT_MAX_RESULTS)
        if isinstance(raw_max, bool):
            raise PolicyError(f"Max results must be between 1 and {search.MAX_RESULTS_CAP}.")
        try:
            mr = int(raw_max)
        except (TypeError, ValueError) as error:
            raise PolicyError(f"Max results must be between 1 and {search.MAX_RESULTS_CAP}.") from error
        if not 1 <= mr <= search.MAX_RESULTS_CAP:
            raise PolicyError(f"Max results must be between 1 and {search.MAX_RESULTS_CAP}.")
        return {"max_results": mr}
    return {}


# --- Grants (CAP-01, CAP-02) ------------------------------------------------

def get_grant(session: Session, owner: Owner, workspace: Workspace, capability: str,
              refresh: bool = False) -> CapabilityGrant | None:
    stmt = select(CapabilityGrant).where(
        CapabilityGrant.owner_id == owner.id,
        CapabilityGrant.workspace_id == workspace.id,
        CapabilityGrant.capability == capability,
    )
    if refresh:
        stmt = stmt.execution_options(populate_existing=True)
    return session.scalar(stmt)


def list_grants(session: Session, owner: Owner, workspace: Workspace) -> dict[str, CapabilityGrant]:
    rows = session.scalars(select(CapabilityGrant).where(
        CapabilityGrant.owner_id == owner.id,
        CapabilityGrant.workspace_id == workspace.id,
    ))
    return {g.capability: g for g in rows}


def _invalidate_approvals(session: Session, owner: Owner, workspace: Workspace, capability: str,
                          statuses: tuple[str, ...], stamp: datetime) -> None:
    session.execute(
        update(CapabilityApproval)
        .where(
            CapabilityApproval.owner_id == owner.id,
            CapabilityApproval.workspace_id == workspace.id,
            CapabilityApproval.capability == capability,
            CapabilityApproval.status.in_(statuses),
        )
        .values(status="expired", decided_at=stamp)
    )


def save_grant(session: Session, owner: Owner, workspace: Workspace, capability: str, *, enabled: bool,
               grant_level: str, allowed_providers: list[str] | tuple[str, ...] | None = None,
               config: dict[str, Any] | None = None, max_calls_per_hour: int | None = None,
               terms_reviewed: bool = False, fresh_auth: bool = False, actor: str = "owner") -> CapabilityGrant:
    spec = get_spec(capability)
    if spec is None:
        raise PolicyError("Unknown capability.")
    if workspace.kind not in spec.allowed_scopes:
        raise PolicyError(f"Capability {capability} is not allowed in {workspace.kind} workspaces.")

    # Lock order: owners -> capability_grants -> capability_approvals.
    services.lock_owner(session, owner)
    grant = get_grant(session, owner, workspace, capability, refresh=True)
    now = utcnow()

    # Disabling a grant must never be blocked by bad config, provider or limit inputs,
    # and invalidates all outstanding approvals so none can regain authority on re-enable.
    if not enabled:
        if grant is None:
            grant = CapabilityGrant(
                owner_id=owner.id,
                workspace_id=workspace.id,
                capability=capability,
                grant_level="L0",
                enabled=False,
                approved_at=None,
                allowed_providers=list(spec.default_providers),
                config=dict(spec.default_config),
                max_calls_per_hour=spec.default_max_calls_per_hour,
            )
            session.add(grant)
        else:
            grant.enabled = False
            grant.grant_level = "L0"
            grant.approved_at = None
            grant.revision = uuid.uuid4()
        _invalidate_approvals(session, owner, workspace, capability, ("pending", "approved"), now)
        session.flush()
        services.audit(session, actor=actor, action="capability.grant_update", owner_id=owner.id,
                       workspace_id=workspace.id, target_type="capability_grant", target_id=grant.id,
                       capability=capability, enabled=False, grant_level="L0",
                       providers=list(grant.allowed_providers), max_calls_per_hour=grant.max_calls_per_hour)
        return grant

    if grant_level not in LEVEL_RANK:
        raise PolicyError("Unknown grant level.")
    if LEVEL_RANK[grant_level] > LEVEL_RANK[spec.max_grant_level]:
        raise PolicyError(f"{spec.title} supports at most {spec.max_grant_level}.")
    if grant_level == "L0":
        raise PolicyError("Choose a grant level above L0 to enable this capability.")
    limit = spec.default_max_calls_per_hour if max_calls_per_hour is None else int(max_calls_per_hour)
    if not 1 <= limit <= 1000:
        raise PolicyError("Hourly limit must be between 1 and 1000.")
    providers = list(spec.default_providers if allowed_providers is None else allowed_providers)
    if any(p not in spec.available_providers for p in providers):
        raise PolicyError("One or more selected providers are not supported for this capability.")
    if spec.available_providers and not providers:
        raise PolicyError("Select at least one allowed provider.")
    providers = list(dict.fromkeys(providers))
    clean_cfg = validate_config(spec, config)

    enabling = grant is None or not grant.enabled or grant.approved_at is None
    escalating = grant is not None and LEVEL_RANK[grant_level] > LEVEL_RANK[grant.grant_level]
    expanding_providers = grant is not None and bool(set(providers) - set(grant.allowed_providers or []))
    changing_external_cfg = (
        spec.requires_external_terms and grant is not None and clean_cfg != (grant.config or {})
    )
    if (enabling or escalating or expanding_providers or changing_external_cfg) and not fresh_auth:
        raise PolicyError("Enabling, escalating or expanding external capability scope requires a sign-in "
                          "from the last 15 minutes.")
    if spec.requires_external_terms and (enabling or expanding_providers) and not terms_reviewed:
        raise PolicyError("Confirm that you reviewed the external data provider terms before enabling or "
                          "adding external providers.")

    if grant is None:
        grant = CapabilityGrant(
            owner_id=owner.id,
            workspace_id=workspace.id,
            capability=capability,
            grant_level=grant_level,
            enabled=True,
            approved_at=now,
            allowed_providers=providers,
            config=clean_cfg,
            max_calls_per_hour=limit,
        )
        session.add(grant)
    else:
        grant.enabled = True
        grant.grant_level = grant_level
        if enabling or escalating or expanding_providers or changing_external_cfg:
            grant.approved_at = now
        grant.allowed_providers = providers
        grant.config = clean_cfg
        grant.max_calls_per_hour = limit
        grant.revision = uuid.uuid4()
    if not spec.read_only and LEVEL_RANK[grant_level] < LEVEL_RANK["L3"]:
        _invalidate_approvals(session, owner, workspace, capability, ("pending", "approved"), now)
    session.flush()
    services.audit(session, actor=actor, action="capability.grant_update", owner_id=owner.id,
                   workspace_id=workspace.id, target_type="capability_grant", target_id=grant.id,
                   capability=capability, enabled=True, grant_level=grant_level,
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
    # Strict lock order: owners -> capability_grants -> capability_approvals.
    services.lock_owner(session, owner)
    approval = session.scalar(
        select(CapabilityApproval)
        .where(CapabilityApproval.id == approval_id, CapabilityApproval.owner_id == owner.id,
               CapabilityApproval.workspace_id == workspace.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if approval is None:
        raise services.NotFound("Approval request not found.")
    # Evaluate expiry AFTER acquiring the row lock.
    stamp = now or utcnow()
    if approval.status != "pending":
        raise PolicyError(f"Approval is already {approval.status}.")
    if approval.expires_at <= stamp:
        approval.status = "expired"
        approval.decided_at = stamp
        services.audit(session, actor="owner", action="capability.approval_decide", outcome="rejected",
                       owner_id=owner.id, workspace_id=workspace.id, target_type="capability_approval",
                       target_id=approval.id, capability=approval.capability, reason="expired")
        raise PolicyError("Approval request has expired.")
    if approve:
        grant = get_grant(session, owner, workspace, approval.capability, refresh=True)
        if (grant is None or not grant.enabled or grant.approved_at is None
                or LEVEL_RANK.get(grant.grant_level, 0) < LEVEL_RANK["L3"]):
            raise PolicyError("Approving this action requires an active L3 or higher grant.")
        if not fresh_auth:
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
    """Verify exact owner, workspace, capability, arguments, nonce and post-lock expiry, then consume once.

    Uses populate_existing=True under FOR UPDATE plus a conditional UPDATE ... WHERE status = 'approved'
    so concurrent sessions can never consume the same approval twice. Raises _ExpiredApproval when the
    row was still marked approved past its expiry so the caller can persist status='expired' outside a
    rolled-back savepoint.
    """
    if approval_id is None or not nonce:
        return None
    approval = session.scalar(
        select(CapabilityApproval)
        .where(CapabilityApproval.id == approval_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if approval is None:
        return None
    if approval.owner_id != owner.id or approval.workspace_id != workspace.id or approval.capability != capability:
        return None
    if approval.status != "approved":
        return None
    # Evaluate expiry AFTER acquiring the row lock.
    stamp = now or utcnow()
    if approval.expires_at <= stamp:
        raise _ExpiredApproval(approval.id)
    if not hmac.compare_digest(approval.nonce, nonce):
        return None
    expected = action_hash(owner.id, workspace.id, capability, clean_args)
    if not hmac.compare_digest(approval.action_hash, expected):
        return None
    consumed_id = session.scalar(
        update(CapabilityApproval)
        .where(
            CapabilityApproval.id == approval.id,
            CapabilityApproval.owner_id == owner.id,
            CapabilityApproval.workspace_id == workspace.id,
            CapabilityApproval.capability == capability,
            CapabilityApproval.status == "approved",
            CapabilityApproval.expires_at > stamp,
        )
        .values(status="consumed", consumed_at=stamp)
        .returning(CapabilityApproval.id)
    )
    if consumed_id is None:
        return None
    session.refresh(approval)
    return approval


def mark_approval_expired(session: Session, owner: Owner, workspace: Workspace, approval_id: uuid.UUID) -> None:
    session.execute(
        update(CapabilityApproval)
        .where(
            CapabilityApproval.id == approval_id,
            CapabilityApproval.owner_id == owner.id,
            CapabilityApproval.workspace_id == workspace.id,
            CapabilityApproval.status.in_(("pending", "approved")),
        )
        .values(status="expired", decided_at=utcnow())
    )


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


# --- Audit, admission & execution (CAP-01, CAP-02, CAP-03) ------------------

def _audit_action(capability: str, actor: str) -> str:
    spec = get_spec(capability)
    if actor == "robot_tool":
        return f"tool.{spec.mcp_tool or 'unknown'}" if spec else "tool.unknown"
    return f"capability.{capability}"


def _audit_only(session: Session, *, owner: Owner, workspace: Workspace, capability: str, actor: str,
                grant_level: str, provider: str, outcome: str, reason: str, duration_ms: int,
                audit_fields: dict[str, Any] | None = None) -> None:
    audit_outcome = "pending" if outcome == "approval_required" else outcome
    services.audit(session, actor=actor, action=_audit_action(capability, actor), outcome=audit_outcome,
                   owner_id=owner.id, workspace_id=workspace.id, reason=reason,
                   grant_level=grant_level, provider=provider, duration_ms=max(0, duration_ms),
                   **(audit_fields or {}))


def _record_app_execution(session: Session, *, owner: Owner, workspace: Workspace, capability: str, actor: str,
                          grant_level: str, provider: str, outcome: str, reason: str, duration_ms: int,
                          approval_id: uuid.UUID | None = None,
                          audit_fields: dict[str, Any] | None = None) -> None:
    if actor != "robot_tool":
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
    _audit_only(session, owner=owner, workspace=workspace, capability=capability, actor=actor,
                grant_level=grant_level, provider=provider, outcome=outcome, reason=reason,
                duration_ms=duration_ms, audit_fields=audit_fields)


def _admit_db(session: Session, owner: Owner, workspace: Workspace, capability: str, *,
              actor: str, reserve: bool) -> tuple[str, uuid.UUID | None, str, list[str], dict[str, Any], uuid.UUID | None]:
    """Call the least-privilege SECURITY DEFINER admission function for the caller's role."""
    if actor == "robot_tool":
        row = session.execute(
            sa_text("SELECT status, execution_id, grant_level, allowed_providers, config, grant_revision "
                    "FROM public.sanding_robot_capability_admit(:owner, :ws, :cap)"),
            {"owner": owner.id, "ws": workspace.id, "cap": capability},
        ).one()
    else:
        row = session.execute(
            sa_text("SELECT status, execution_id, grant_level, allowed_providers, config, grant_revision "
                    "FROM public.sanding_app_capability_admit(:owner, :ws, :cap, :reserve)"),
            {"owner": owner.id, "ws": workspace.id, "cap": capability, "reserve": reserve},
        ).one()
    providers = list(row[3]) if isinstance(row[3], list) else []
    cfg = dict(row[4]) if isinstance(row[4], dict) else {}
    return str(row[0]), row[1], str(row[2]), providers, cfg, row[5]


def _finish_db(session: Session, execution_id: uuid.UUID, grant_revision: uuid.UUID, *, actor: str, outcome: str,
               provider: str, reason: str, duration_ms: int, expected_session_epoch: int | None = None) -> str:
    """Atomically verify grant revision, optional session epoch and provider under DB locks, then finalize."""
    if actor == "robot_tool":
        status = session.scalar(
            sa_text("SELECT public.sanding_robot_capability_finish(:eid, :rev, :outcome, :provider, :reason, :ms)"),
            {"eid": execution_id, "rev": grant_revision, "outcome": outcome,
             "provider": provider, "reason": reason, "ms": max(0, duration_ms)},
        )
    else:
        status = session.scalar(
            sa_text("SELECT public.sanding_app_capability_finish(:eid, :rev, :outcome, :provider, :reason, :ms, :ep)"),
            {"eid": execution_id, "rev": grant_revision, "outcome": outcome,
             "provider": provider, "reason": reason, "ms": max(0, duration_ms), "ep": expected_session_epoch},
        )
    return str(status or "interrupted")


def admit_weather(session: Session, owner: Owner, workspace: Workspace, arguments: dict[str, Any] | None = None, *,
                  actor: str = "owner",
                  audit_fields: dict[str, Any] | None = None) -> tuple[WeatherAdmission | None, ExecutionResult | None]:
    """Phase 1 for weather: validate & reserve a quota slot in a short DB transaction (no HTTP yet)."""
    started = time.monotonic()
    spec = REGISTRY[WEATHER]

    def elapsed() -> int:
        return int((time.monotonic() - started) * 1000)

    if workspace.kind not in spec.allowed_scopes:
        _record_app_execution(session, owner=owner, workspace=workspace, capability=WEATHER, actor=actor,
                              grant_level="L0", provider="", outcome="denied", reason="scope_not_allowed",
                              duration_ms=elapsed(), audit_fields=audit_fields)
        return None, ExecutionResult("denied", "scope_not_allowed")

    try:
        clean_args = validate_arguments(spec, arguments)
    except ValueError:
        _record_app_execution(session, owner=owner, workspace=workspace, capability=WEATHER, actor=actor,
                              grant_level="L0", provider="", outcome="rejected", reason="invalid_arguments",
                              duration_ms=elapsed(), audit_fields=audit_fields)
        return None, ExecutionResult("rejected", "invalid_arguments")

    status, eid, level, providers, raw_cfg, rev = _admit_db(session, owner, workspace, WEATHER, actor=actor, reserve=True)
    if status == "denied" or eid is None or rev is None:
        if status == "rate_limited":
            _record_app_execution(session, owner=owner, workspace=workspace, capability=WEATHER, actor=actor,
                                  grant_level=level, provider="", outcome="rejected", reason="rate_limited",
                                  duration_ms=elapsed(), audit_fields=audit_fields)
            return None, ExecutionResult("rejected", "rate_limited")
        _record_app_execution(session, owner=owner, workspace=workspace, capability=WEATHER, actor=actor,
                              grant_level="L0", provider="", outcome="denied", reason="grant_disabled",
                              duration_ms=elapsed(), audit_fields=audit_fields)
        return None, ExecutionResult("denied", "grant_disabled")

    try:
        cfg = validate_config(spec, raw_cfg)
    except PolicyError:
        _finish_db(session, eid, rev, actor=actor, outcome="error", provider="", reason="invalid_config",
                   duration_ms=elapsed())
        _audit_only(session, owner=owner, workspace=workspace, capability=WEATHER, actor=actor,
                    grant_level=level, provider="", outcome="error", reason="invalid_config",
                    duration_ms=elapsed(), audit_fields=audit_fields)
        return None, ExecutionResult("error", "provider_unavailable")

    return WeatherAdmission(
        execution_id=eid,
        grant_revision=rev,
        grant_level=level,
        allowed_providers=tuple(providers),
        location=cfg["location"],
        latitude=cfg["latitude"],
        longitude=cfg["longitude"],
        timezone=owner.timezone,
        days=clean_args["days"],
        timeout_seconds=spec.timeout_seconds,
        started_monotonic=started,
    ), None


def sweep_stale_executions(session: Session, max_age_seconds: int = 60) -> int:
    """Move orphaned in-flight capability reservations older than max_age_seconds to error/interrupted."""
    result = session.scalar(
        sa_text("SELECT public.sanding_sweep_stale_executions(:age)"),
        {"age": max(0, int(max_age_seconds))},
    )
    return int(result or 0)


@contextlib.contextmanager
def _capability_dispatch_guard(owner_id: uuid.UUID, workspace_id: uuid.UUID, capability: str,
                               grant_revision: uuid.UUID, provider: str, *, actor: str,
                               timeout_s: float = 2.0,
                               expected_session_epoch: int | None = None) -> Iterator[bool]:
    """Hold owners (FOR SHARE on console path to serialize session_epoch updates; FOR KEY SHARE on
    robot path) -> capability_grants (FOR SHARE) strictly across the brief HTTP request-write step.

    Prevents grant revocation or console sign-out from committing between final authorization and
    sending outbound request bytes, while keeping DNS/TLS connect and response reads outside DB locks.
    """
    timeout_ms = max(50, int(min(timeout_s, 1.0) * 1000))
    cm = session_scope()
    try:
        session = cm.__enter__()
    except Exception:
        yield False
        return
    try:
        try:
            session.execute(sa_text("SELECT set_config('statement_timeout', :ms, true)"), {"ms": str(timeout_ms)})
            if actor == "robot_tool":
                ok = session.scalar(
                    sa_text("SELECT public.sanding_robot_capability_lock_dispatch(:o, :w, :cap, :rev, :prov)"),
                    {"o": owner_id, "w": workspace_id, "cap": capability, "rev": grant_revision, "prov": provider},
                )
            else:
                ok = session.scalar(
                    sa_text("SELECT public.sanding_app_capability_lock_dispatch(:o, :w, :cap, :rev, :prov, :ep)"),
                    {"o": owner_id, "w": workspace_id, "cap": capability, "rev": grant_revision, "prov": provider,
                     "ep": expected_session_epoch},
                )
            allowed = bool(ok)
        except Exception:
            allowed = False
        yield allowed
    finally:
        with contextlib.suppress(Exception):
            cm.__exit__(None, None, None)


def _capability_provider_still_allowed(owner_id: uuid.UUID, workspace_id: uuid.UUID, capability: str,
                                       grant_revision: uuid.UUID, provider: str, timeout_s: float = 2.0, *,
                                       actor: str = "owner", expected_session_epoch: int | None = None) -> bool:
    """Short bounded read-only check bound to grant_revision and optional session_epoch; fails closed."""
    with _capability_dispatch_guard(owner_id, workspace_id, capability, grant_revision, provider, actor=actor,
                                    timeout_s=timeout_s, expected_session_epoch=expected_session_epoch) as allowed:
        return allowed


@contextlib.contextmanager
def _weather_dispatch_guard(owner_id: uuid.UUID, workspace_id: uuid.UUID, grant_revision: uuid.UUID,
                            provider: str, *, actor: str, timeout_s: float = 2.0,
                            expected_session_epoch: int | None = None) -> Iterator[bool]:
    with _capability_dispatch_guard(owner_id, workspace_id, WEATHER, grant_revision, provider, actor=actor,
                                    timeout_s=timeout_s, expected_session_epoch=expected_session_epoch) as allowed:
        yield allowed


def _weather_provider_still_allowed(owner_id: uuid.UUID, workspace_id: uuid.UUID,
                                    grant_revision: uuid.UUID, provider: str, timeout_s: float = 2.0, *,
                                    actor: str = "owner", expected_session_epoch: int | None = None) -> bool:
    return _capability_provider_still_allowed(owner_id, workspace_id, WEATHER, grant_revision, provider,
                                              timeout_s=timeout_s, actor=actor,
                                              expected_session_epoch=expected_session_epoch)


def finish_weather(session: Session, owner: Owner, workspace: Workspace, admission: WeatherAdmission,
                   report: weather.WeatherReport | None, *, actor: str = "owner",
                   audit_fields: dict[str, Any] | None = None,
                   expected_session_epoch: int | None = None) -> ExecutionResult:
    """Phase 3 for weather: atomically verify grant_revision & epoch under DB locks before releasing data."""
    duration_ms = int((time.monotonic() - admission.started_monotonic) * 1000)
    desired_outcome = "ok" if report is not None else "error"
    desired_provider = report.provider if report is not None else ""
    desired_reason = "ok" if report is not None else "provider_unavailable"
    final_status = _finish_db(
        session, admission.execution_id, admission.grant_revision,
        actor=actor, outcome=desired_outcome, provider=desired_provider,
        reason=desired_reason, duration_ms=duration_ms,
        expected_session_epoch=expected_session_epoch,
    )
    if final_status == "revoked":
        _audit_only(session, owner=owner, workspace=workspace, capability=WEATHER, actor=actor,
                    grant_level=admission.grant_level, provider=desired_provider,
                    outcome="denied", reason="revoked_in_flight", duration_ms=duration_ms,
                    audit_fields=audit_fields)
        return ExecutionResult("denied", "revoked_in_flight")
    if final_status == "interrupted":
        _audit_only(session, owner=owner, workspace=workspace, capability=WEATHER, actor=actor,
                    grant_level=admission.grant_level, provider=desired_provider,
                    outcome="error", reason="interrupted", duration_ms=duration_ms,
                    audit_fields=audit_fields)
        return ExecutionResult("error", "interrupted")
    if final_status != "ok" or report is None:
        _audit_only(session, owner=owner, workspace=workspace, capability=WEATHER, actor=actor,
                    grant_level=admission.grant_level, provider="", outcome="error",
                    reason="provider_unavailable", duration_ms=duration_ms, audit_fields=audit_fields)
        return ExecutionResult("error", "provider_unavailable")
    _audit_only(session, owner=owner, workspace=workspace, capability=WEATHER, actor=actor,
                grant_level=admission.grant_level, provider=report.provider, outcome="ok",
                reason="ok", duration_ms=duration_ms, audit_fields=audit_fields)
    return ExecutionResult("ok", "ok", provider=report.provider, data=report.to_dict(), durable_memory=False)


def run_weather(owner_id: uuid.UUID, workspace_id: uuid.UUID, arguments: dict[str, Any] | None = None, *,
                actor: str = "owner", fetcher: weather.Fetcher = weather.default_fetch,
                audit_fields: dict[str, Any] | None = None,
                pre_admit: Callable[[Session, Owner], None] | None = None,
                expected_session_epoch: int | None = None) -> ExecutionResult:
    """Single weather orchestration entry point with explicit transaction boundaries.

    Phase 1 (short DB TX): validate, optional session check, reserve quota slot bound to grant_revision.
    Phase 2 (no DB locks during connect/read): fetch weather within shared wall-clock deadline;
                           re-check before connect and hold owners->grant share locks strictly across
                           the HTTP request write step (checking session_epoch for console calls).
    Phase 3 (short DB TX): atomically verify grant_revision & session_epoch under DB locks and finalize.
    """
    with session_scope() as session:
        owner = session.get(Owner, owner_id)
        workspace = session.get(Workspace, workspace_id)
        if owner is None or workspace is None:
            return ExecutionResult("denied", "grant_disabled")
        if pre_admit is not None:
            pre_admit(session, owner)
        admission, denied = admit_weather(session, owner, workspace, arguments, actor=actor, audit_fields=audit_fields)
    if denied is not None or admission is None:
        return denied or ExecutionResult("denied", "grant_disabled")

    def authorize_next(provider: str, remaining_s: float) -> bool:
        return _weather_provider_still_allowed(
            owner_id, workspace_id, admission.grant_revision, provider, remaining_s,
            actor=actor, expected_session_epoch=expected_session_epoch,
        )

    def guard_for(provider: str) -> weather.DispatchGuard:
        def make_guard(remaining_s: float) -> contextlib.AbstractContextManager[bool]:
            return _weather_dispatch_guard(
                owner_id, workspace_id, admission.grant_revision, provider,
                actor=actor, timeout_s=remaining_s, expected_session_epoch=expected_session_epoch,
            )
        return make_guard

    try:
        report: weather.WeatherReport | None = weather.fetch_weather(
            location=admission.location,
            latitude=admission.latitude,
            longitude=admission.longitude,
            timezone_name=admission.timezone,
            days=admission.days,
            allowed_providers=admission.allowed_providers,
            timeout=admission.timeout_seconds,
            fetcher=fetcher,
            authorize_provider=authorize_next,
            dispatch_guard_for=guard_for,
        )
    except Exception:
        report = None

    with session_scope() as session:
        owner = session.get(Owner, owner_id)
        workspace = session.get(Workspace, workspace_id)
        if owner is None or workspace is None:
            return ExecutionResult("error", "provider_unavailable")
        return finish_weather(
            session, owner, workspace, admission, report, actor=actor,
            audit_fields=audit_fields, expected_session_epoch=expected_session_epoch,
        )


def admit_search(session: Session, owner: Owner, workspace: Workspace, arguments: dict[str, Any] | None = None, *,
                 actor: str = "owner", api_key: str | None = None, searxng_url: str | None = None,
                 audit_fields: dict[str, Any] | None = None) -> tuple[SearchAdmission | None, ExecutionResult | None]:
    """Phase 1 for web search: validate & reserve a quota slot in a short DB transaction (no HTTP yet)."""
    started = time.monotonic()
    spec = REGISTRY[WEB_SEARCH]

    def elapsed() -> int:
        return int((time.monotonic() - started) * 1000)

    if workspace.kind not in spec.allowed_scopes:
        _record_app_execution(session, owner=owner, workspace=workspace, capability=WEB_SEARCH, actor=actor,
                              grant_level="L0", provider="", outcome="denied", reason="scope_not_allowed",
                              duration_ms=elapsed(), audit_fields=audit_fields)
        return None, ExecutionResult("denied", "scope_not_allowed")

    try:
        clean_args = validate_arguments(spec, arguments)
    except ValueError:
        _record_app_execution(session, owner=owner, workspace=workspace, capability=WEB_SEARCH, actor=actor,
                              grant_level="L0", provider="", outcome="rejected", reason="invalid_arguments",
                              duration_ms=elapsed(), audit_fields=audit_fields)
        return None, ExecutionResult("rejected", "invalid_arguments")

    resolved_key = settings().jina_api_key if api_key is None else api_key
    resolved_searxng = settings().searxng_url if searxng_url is None else searxng_url
    grant = get_grant(session, owner, workspace, WEB_SEARCH, refresh=True)
    if grant is None or not grant.enabled or grant.approved_at is None or grant.grant_level == "L0":
        _record_app_execution(session, owner=owner, workspace=workspace, capability=WEB_SEARCH, actor=actor,
                              grant_level="L0", provider="", outcome="denied", reason="grant_disabled",
                              duration_ms=elapsed(), audit_fields=audit_fields)
        return None, ExecutionResult("denied", "grant_disabled")
    if not search.has_configured_provider(
        grant.allowed_providers or (), api_key=resolved_key, searxng_url=resolved_searxng,
    ):
        _record_app_execution(session, owner=owner, workspace=workspace, capability=WEB_SEARCH, actor=actor,
                              grant_level=grant.grant_level, provider="", outcome="rejected",
                              reason="provider_not_configured", duration_ms=elapsed(), audit_fields=audit_fields)
        return None, ExecutionResult("error", "provider_not_configured")

    status, eid, level, providers, raw_cfg, rev = _admit_db(
        session, owner, workspace, WEB_SEARCH, actor=actor, reserve=True,
    )
    if status == "denied" or eid is None or rev is None:
        if status == "rate_limited":
            _record_app_execution(session, owner=owner, workspace=workspace, capability=WEB_SEARCH, actor=actor,
                                  grant_level=level, provider="", outcome="rejected", reason="rate_limited",
                                  duration_ms=elapsed(), audit_fields=audit_fields)
            return None, ExecutionResult("rejected", "rate_limited")
        _record_app_execution(session, owner=owner, workspace=workspace, capability=WEB_SEARCH, actor=actor,
                              grant_level="L0", provider="", outcome="denied", reason="grant_disabled",
                              duration_ms=elapsed(), audit_fields=audit_fields)
        return None, ExecutionResult("denied", "grant_disabled")

    try:
        cfg = validate_config(spec, raw_cfg)
    except PolicyError:
        _finish_db(session, eid, rev, actor=actor, outcome="error", provider="", reason="invalid_config",
                   duration_ms=elapsed())
        _audit_only(session, owner=owner, workspace=workspace, capability=WEB_SEARCH, actor=actor,
                    grant_level=level, provider="", outcome="error", reason="invalid_config",
                    duration_ms=elapsed(), audit_fields=audit_fields)
        return None, ExecutionResult("error", "provider_unavailable")

    grant_max = int(cfg["max_results"])
    req_max = clean_args.get("max_results")
    effective_max = min(grant_max, int(req_max)) if req_max is not None else grant_max

    return SearchAdmission(
        execution_id=eid,
        grant_revision=rev,
        grant_level=level,
        allowed_providers=tuple(providers),
        query=clean_args["query"],
        max_results=effective_max,
        timeout_seconds=spec.timeout_seconds,
        started_monotonic=started,
    ), None


def finish_search(session: Session, owner: Owner, workspace: Workspace, admission: SearchAdmission,
                  report: search.SearchReport | None, *, actor: str = "owner",
                  error_reason: str = "provider_unavailable",
                  audit_fields: dict[str, Any] | None = None,
                  expected_session_epoch: int | None = None) -> ExecutionResult:
    """Phase 3 for web search: atomically verify grant_revision & epoch under DB locks before releasing data."""
    duration_ms = int((time.monotonic() - admission.started_monotonic) * 1000)
    desired_outcome = "ok" if report is not None else "error"
    desired_provider = report.provider if report is not None else ""
    desired_reason = "ok" if report is not None else error_reason
    final_status = _finish_db(
        session, admission.execution_id, admission.grant_revision,
        actor=actor, outcome=desired_outcome, provider=desired_provider,
        reason=desired_reason, duration_ms=duration_ms,
        expected_session_epoch=expected_session_epoch,
    )
    if final_status == "revoked":
        _audit_only(session, owner=owner, workspace=workspace, capability=WEB_SEARCH, actor=actor,
                    grant_level=admission.grant_level, provider=desired_provider,
                    outcome="denied", reason="revoked_in_flight", duration_ms=duration_ms,
                    audit_fields=audit_fields)
        return ExecutionResult("denied", "revoked_in_flight")
    if final_status == "interrupted":
        _audit_only(session, owner=owner, workspace=workspace, capability=WEB_SEARCH, actor=actor,
                    grant_level=admission.grant_level, provider=desired_provider,
                    outcome="error", reason="interrupted", duration_ms=duration_ms,
                    audit_fields=audit_fields)
        return ExecutionResult("error", "interrupted")
    if final_status != "ok" or report is None:
        _audit_only(session, owner=owner, workspace=workspace, capability=WEB_SEARCH, actor=actor,
                    grant_level=admission.grant_level, provider="", outcome="error",
                    reason=desired_reason, duration_ms=duration_ms, audit_fields=audit_fields)
        return ExecutionResult("error", desired_reason)
    _audit_only(session, owner=owner, workspace=workspace, capability=WEB_SEARCH, actor=actor,
                grant_level=admission.grant_level, provider=report.provider, outcome="ok",
                reason="ok", duration_ms=duration_ms, audit_fields=audit_fields)
    return ExecutionResult("ok", "ok", provider=report.provider, data=report.to_dict(), durable_memory=False)


def run_search(owner_id: uuid.UUID, workspace_id: uuid.UUID, arguments: dict[str, Any] | None = None, *,
               actor: str = "owner", fetcher: search.Fetcher | None = None,
               api_key: str | None = None, searxng_url: str | None = None,
               audit_fields: dict[str, Any] | None = None,
               pre_admit: Callable[[Session, Owner], None] | None = None,
               expected_session_epoch: int | None = None) -> ExecutionResult:
    """Single web search orchestration entry point with explicit transaction boundaries."""
    with session_scope() as session:
        owner = session.get(Owner, owner_id)
        workspace = session.get(Workspace, workspace_id)
        if owner is None or workspace is None:
            return ExecutionResult("denied", "grant_disabled")
        if pre_admit is not None:
            pre_admit(session, owner)
        admission, denied = admit_search(session, owner, workspace, arguments, actor=actor,
                                         api_key=api_key, searxng_url=searxng_url, audit_fields=audit_fields)
    if denied is not None or admission is None:
        return denied or ExecutionResult("denied", "grant_disabled")

    def authorize_next(provider: str, remaining_s: float) -> bool:
        return _capability_provider_still_allowed(
            owner_id, workspace_id, WEB_SEARCH, admission.grant_revision, provider, remaining_s,
            actor=actor, expected_session_epoch=expected_session_epoch,
        )

    def guard_for(provider: str) -> search.DispatchGuard:
        def make_guard(remaining_s: float) -> contextlib.AbstractContextManager[bool]:
            return _capability_dispatch_guard(
                owner_id, workspace_id, WEB_SEARCH, admission.grant_revision, provider,
                actor=actor, timeout_s=remaining_s, expected_session_epoch=expected_session_epoch,
            )
        return make_guard

    resolved_key = settings().jina_api_key if api_key is None else api_key
    resolved_searxng = settings().searxng_url if searxng_url is None else searxng_url
    error_reason = "provider_unavailable"
    try:
        report: search.SearchReport | None = search.fetch_search(
            query=admission.query,
            max_results=admission.max_results,
            allowed_providers=admission.allowed_providers,
            api_key=resolved_key,
            searxng_url=resolved_searxng,
            timeout=admission.timeout_seconds,
            fetcher=fetcher,
            authorize_provider=authorize_next,
            dispatch_guard_for=guard_for,
        )
    except search.SearchError as err:
        report = None
        if str(err) in ("provider_not_configured", "provider_auth_failed", "provider_rate_limited",
                        "deadline_exceeded"):
            error_reason = str(err)
    except Exception:
        report = None

    with session_scope() as session:
        owner = session.get(Owner, owner_id)
        workspace = session.get(Workspace, workspace_id)
        if owner is None or workspace is None:
            return ExecutionResult("error", "provider_unavailable")
        return finish_search(
            session, owner, workspace, admission, report, actor=actor,
            error_reason=error_reason, audit_fields=audit_fields,
            expected_session_epoch=expected_session_epoch,
        )


def execute(session: Session, owner: Owner, workspace: Workspace, capability: str,
            arguments: dict[str, Any] | None = None, *, actor: str = "owner",
            approval_id: uuid.UUID | None = None, approval_nonce: str | None = None,
            now: datetime | None = None,
            audit_fields: dict[str, Any] | None = None) -> ExecutionResult:
    """Enforce registry, scope, grant level, bound approval and rate limits for local capabilities.

    External HTTP capabilities (weather.forecast, web.search) MUST use run_weather() / run_search()
    so DNS/TLS connection setup and HTTP response reads run outside database transactions while only
    the brief HTTP request-write step runs inside the dispatch lock transaction.
    """
    started = time.monotonic()

    def elapsed() -> int:
        return int((time.monotonic() - started) * 1000)

    def record(cap: str, grant_level: str, provider: str, outcome: str, reason: str,
               aid: uuid.UUID | None = None) -> None:
        _record_app_execution(session, owner=owner, workspace=workspace, capability=cap, actor=actor,
                              grant_level=grant_level, provider=provider, outcome=outcome, reason=reason,
                              duration_ms=elapsed(), approval_id=aid, audit_fields=audit_fields)

    spec = get_spec(capability)
    if spec is None:
        record("unknown", "L0", "", "rejected", "unknown_capability")
        return ExecutionResult("rejected", "unknown_capability")

    if spec.name == WEATHER:
        raise PolicyError("Use run_weather() so weather connection setup and response reads run outside "
                          "a single database transaction.")
    if spec.name == WEB_SEARCH:
        raise PolicyError("Use run_search() so search connection setup and response reads run outside "
                          "a single database transaction.")

    if workspace.kind not in spec.allowed_scopes:
        record(spec.name, "L0", "", "denied", "scope_not_allowed")
        return ExecutionResult("denied", "scope_not_allowed")

    try:
        clean_args = validate_arguments(spec, arguments)
    except ValueError:
        record(spec.name, "L0", "", "rejected", "invalid_arguments")
        return ExecutionResult("rejected", "invalid_arguments")

    # Local write capability: strict lock order owners -> capability_grants, checking shared quota.
    status, _eid, level, _providers, _cfg, _rev = _admit_db(
        session, owner, workspace, spec.name, actor=actor, reserve=False,
    )
    if status == "denied":
        record(spec.name, "L0", "", "denied", "grant_disabled")
        return ExecutionResult("denied", "grant_disabled")

    has_approval_token = approval_id is not None or approval_nonce is not None
    require_approval = False

    if level == "L1":
        record(spec.name, level, "", "denied", "read_only_grant")
        return ExecutionResult("denied", "read_only_grant")
    if level == "L2":
        if has_approval_token:
            record(spec.name, level, "", "denied", "recommend_only")
            return ExecutionResult("denied", "recommend_only")
        stamp = now or utcnow()
        pending = request_approval(session, owner, workspace, spec.name, clean_args, requested_by=actor,
                                   reason="Recommended under L2 grant", now=stamp) if actor != "robot_tool" else None
        record(spec.name, level, "", "approval_required", "recommend_only", pending.id if pending else None)
        return ExecutionResult("approval_required", "recommend_only",
                               approval_id=pending.id if pending else None,
                               approval_nonce=pending.nonce if pending else None)
    if level == "L3":
        if not has_approval_token:
            stamp = now or utcnow()
            pending = request_approval(session, owner, workspace, spec.name, clean_args, requested_by=actor,
                                       reason="Awaiting owner approval under L3 grant",
                                       now=stamp) if actor != "robot_tool" else None
            record(spec.name, level, "", "approval_required", "approval_required", pending.id if pending else None)
            return ExecutionResult("approval_required", "approval_required",
                                   approval_id=pending.id if pending else None,
                                   approval_nonce=pending.nonce if pending else None)
        require_approval = True
    elif has_approval_token:
        # Even under L4/L5, an explicitly supplied approval token must be verified and consumed once.
        require_approval = True

    if status == "rate_limited":
        record(spec.name, level, "", "rejected", "rate_limited")
        return ExecutionResult("rejected", "rate_limited")

    if spec.name == REMINDER_CREATE:
        due_at = datetime.fromisoformat(clean_args["due_at"].replace("Z", "+00:00"))
        consumed_id: uuid.UUID | None = None
        # Consume approval and create reminder atomically in a savepoint so a rejected action
        # (for example, a due_at that has since passed) never burns the owner's single-use approval.
        try:
            with session.begin_nested():
                if require_approval:
                    consumed = verify_and_consume_approval(
                        session, owner, workspace, spec.name, clean_args,
                        approval_id=approval_id, nonce=approval_nonce, now=now,
                    )
                    if consumed is None:
                        raise _InvalidApproval()
                    consumed_id = consumed.id
                stamp_now = now or utcnow()
                reminder = services.create_reminder(
                    session, owner, title=clean_args["title"], notes=clean_args["notes"],
                    due_at=due_at, recurrence=clean_args["recurrence"], now=stamp_now,
                )
        except _ExpiredApproval as expired:
            # Persist status='expired' outside the rolled-back savepoint so the button disappears.
            mark_approval_expired(session, owner, workspace, expired.approval_id)
            record(spec.name, level, "", "rejected", "approval_expired", expired.approval_id)
            return ExecutionResult("rejected", "approval_expired")
        except _InvalidApproval:
            record(spec.name, level, "", "rejected", "invalid_approval")
            return ExecutionResult("rejected", "invalid_approval")
        except ValueError:
            record(spec.name, level, "local", "rejected", "invalid_arguments")
            return ExecutionResult("rejected", "invalid_arguments")
        record(spec.name, level, "local", "ok", "ok", consumed_id)
        return ExecutionResult(
            "ok", "ok", provider="local",
            data={"reminder_id": str(reminder.id), "title": reminder.title, "due_at": clean_args["due_at"]},
            approval_id=consumed_id,
            durable_memory=False,
        )

    return ExecutionResult("error", "unhandled_capability")
