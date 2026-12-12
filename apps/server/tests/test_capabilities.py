"""Capability registry, L0-L5 grants, bound approvals, zero-account weather and UI-02 tests."""

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from sanding import capabilities, cli, mcp_tools, services, weather
from sanding.models import CapabilityApproval, CapabilityExecution, CapabilityGrant, Memory, Reminder, Workspace
from sanding.scheduling import utcnow
from sanding.web.app import app

from .conftest import make_owner
from .test_web import csrf_of, login

OPEN_METEO_OK = json.dumps({
    "current": {
        "temperature_2m": 30.4,
        "apparent_temperature": 33.8,
        "relative_humidity_2m": 74,
        "weather_code": 2,
        "wind_speed_10m": 12.6,
    },
    "daily": {
        "time": ["2026-12-12", "2026-12-13"],
        "weather_code": [80, 3],
        "temperature_2m_max": [32.1, 31.0],
        "temperature_2m_min": [25.2, 24.8],
        "precipitation_probability_max": [65, 30],
    },
}).encode("utf-8")

MET_NO_OK = json.dumps({
    "properties": {
        "timeseries": [
            {
                "time": "2026-12-12T06:00:00Z",
                "data": {
                    "instant": {"details": {"air_temperature": 29.5, "relative_humidity": 78.0, "wind_speed": 3.0}},
                    "next_1_hours": {"summary": {"symbol_code": "partlycloudy_day"}},
                },
            },
            {
                "time": "2026-12-12T12:00:00Z",
                "data": {
                    "instant": {"details": {"air_temperature": 27.0, "relative_humidity": 82.0, "wind_speed": 2.5}},
                    "next_1_hours": {"summary": {"symbol_code": "lightrain_night"}},
                },
            },
        ]
    }
}).encode("utf-8")


def mock_fetcher(responses: dict[str, bytes | Exception], seen: list[str] | None = None):
    def fetch(url: str, timeout: float, headers: dict[str, str]) -> bytes:
        if seen is not None:
            seen.append(url)
        for host, payload in responses.items():
            if host in url:
                if isinstance(payload, Exception):
                    raise payload
                return payload
        raise weather.ProviderError("unexpected_host")
    return fetch


def test_capability_is_deny_by_default(session):
    owner = make_owner(session)
    ws = services.personal_workspace(session, owner)
    result = capabilities.execute(session, owner, ws, capabilities.WEATHER, {"days": 1},
                                  fetcher=mock_fetcher({"api.open-meteo.com": OPEN_METEO_OK}))
    assert (result.outcome, result.reason) == ("denied", "grant_disabled")


def test_weather_capability_read_only_and_never_writes_memory(session):
    owner = make_owner(session)
    ws = services.personal_workspace(session, owner)
    capabilities.save_grant(
        session, owner, ws, capabilities.WEATHER,
        enabled=True, grant_level="L1", allowed_providers=["open-meteo"],
        config={"location": "Jakarta", "latitude": -6.2088, "longitude": 106.8456},
        terms_reviewed=True, fresh_auth=True,
    )
    result = capabilities.execute(
        session, owner, ws, capabilities.WEATHER, {"days": 2},
        fetcher=mock_fetcher({"api.open-meteo.com": OPEN_METEO_OK}),
    )
    assert result.outcome == "ok" and result.provider == "open-meteo" and result.durable_memory is False
    assert result.data["location"] == "Jakarta"
    assert result.data["current"]["temperature_c"] == 30.4
    assert result.data["current"]["condition"] == "Partly cloudy"
    assert len(result.data["forecast"]) == 2
    assert session.scalars(select(Memory)).all() == []


def test_provider_fallback_respects_allowlist(session):
    owner = make_owner(session)
    ws = services.personal_workspace(session, owner)

    # Disallowed fallback: only open-meteo allowed, so met-no must never be called when open-meteo fails.
    capabilities.save_grant(
        session, owner, ws, capabilities.WEATHER,
        enabled=True, grant_level="L1", allowed_providers=["open-meteo"],
        terms_reviewed=True, fresh_auth=True,
    )
    seen: list[str] = []
    res = capabilities.execute(
        session, owner, ws, capabilities.WEATHER, {"days": 1},
        fetcher=mock_fetcher({"api.open-meteo.com": weather.ProviderError("down"), "api.met.no": MET_NO_OK}, seen),
    )
    assert (res.outcome, res.reason) == ("error", "provider_unavailable")
    assert len(seen) == 1 and "api.open-meteo.com" in seen[0]

    # Allowed fallback: enabling met-no allows clean fallback.
    capabilities.save_grant(
        session, owner, ws, capabilities.WEATHER,
        enabled=True, grant_level="L1", allowed_providers=["open-meteo", "met-no"],
        terms_reviewed=True, fresh_auth=True,
    )
    seen.clear()
    res = capabilities.execute(
        session, owner, ws, capabilities.WEATHER, {"days": 1},
        fetcher=mock_fetcher({"api.open-meteo.com": weather.ProviderError("down"), "api.met.no": MET_NO_OK}, seen),
    )
    assert res.outcome == "ok" and res.provider == "met-no"
    assert res.data["current"]["temperature_c"] == 29.5
    assert len(seen) == 2 and "api.met.no" in seen[1]


def test_untrusted_provider_payload_and_bad_args_rejected(session):
    owner = make_owner(session)
    ws = services.personal_workspace(session, owner)
    capabilities.save_grant(
        session, owner, ws, capabilities.WEATHER,
        enabled=True, grant_level="L1", allowed_providers=["open-meteo"],
        terms_reviewed=True, fresh_auth=True,
    )
    # Out-of-range temperature rejected safely.
    bad_temp = json.dumps({
        "current": {"temperature_2m": 999, "weather_code": 0},
        "daily": {"time": ["2026-12-12"], "weather_code": [0], "temperature_2m_max": [30], "temperature_2m_min": [20]},
    }).encode("utf-8")
    res = capabilities.execute(session, owner, ws, capabilities.WEATHER, {"days": 1},
                               fetcher=mock_fetcher({"api.open-meteo.com": bad_temp}))
    assert (res.outcome, res.reason) == ("error", "provider_unavailable")

    # Disallowed host rejected by default_fetch before any network I/O.
    with pytest.raises(weather.ProviderError, match="host_not_allowed"):
        weather.default_fetch("https://169.254.169.254/latest/meta-data", 2.0, {})

    # Undeclared or invalid arguments rejected.
    bad_arg = capabilities.execute(session, owner, ws, capabilities.WEATHER, {"days": 9})
    assert (bad_arg.outcome, bad_arg.reason) == ("rejected", "invalid_arguments")
    extra_arg = capabilities.execute(session, owner, ws, capabilities.WEATHER, {"days": 1, "url": "http://evil"})
    assert (extra_arg.outcome, extra_arg.reason) == ("rejected", "invalid_arguments")


def test_workspace_scope_and_hourly_rate_limit_enforced(session):
    owner = make_owner(session)
    ws = services.personal_workspace(session, owner)
    company = Workspace(owner_id=owner.id, name="Work", kind="company")
    session.add(company)
    session.flush()

    # Personal-only capability denied in company workspace.
    with pytest.raises(capabilities.PolicyError):
        capabilities.save_grant(session, owner, company, capabilities.WEATHER, enabled=True, grant_level="L1",
                                terms_reviewed=True, fresh_auth=True)
    res = capabilities.execute(session, owner, company, capabilities.WEATHER, {"days": 1})
    assert (res.outcome, res.reason) == ("denied", "scope_not_allowed")

    # Hourly call limit enforced server-side.
    capabilities.save_grant(session, owner, ws, capabilities.WEATHER, enabled=True, grant_level="L1",
                            allowed_providers=["open-meteo"], max_calls_per_hour=2,
                            terms_reviewed=True, fresh_auth=True)
    fetch = mock_fetcher({"api.open-meteo.com": OPEN_METEO_OK})
    assert capabilities.execute(session, owner, ws, capabilities.WEATHER, {"days": 1}, fetcher=fetch).outcome == "ok"
    assert capabilities.execute(session, owner, ws, capabilities.WEATHER, {"days": 1}, fetcher=fetch).outcome == "ok"
    third = capabilities.execute(session, owner, ws, capabilities.WEATHER, {"days": 1}, fetcher=fetch)
    assert (third.outcome, third.reason) == ("rejected", "rate_limited")


def test_grant_levels_and_bound_approvals_l1_to_l4(session):
    owner = make_owner(session)
    other = make_owner(session, username="other")
    ws = services.personal_workspace(session, owner)
    other_ws = services.personal_workspace(session, other)
    due = (utcnow() + timedelta(days=1)).isoformat(timespec="seconds").replace("+00:00", "Z")
    args = {"title": "Submit quarterly report", "due_at": due, "recurrence": "none", "notes": ""}

    # Cannot grant above max_grant_level.
    with pytest.raises(capabilities.PolicyError):
        capabilities.save_grant(session, owner, ws, capabilities.WEATHER, enabled=True, grant_level="L4",
                                terms_reviewed=True, fresh_auth=True)

    # L1: read-only grant refuses write capability.
    capabilities.save_grant(session, owner, ws, capabilities.REMINDER_CREATE, enabled=True, grant_level="L1",
                            fresh_auth=True)
    res = capabilities.execute(session, owner, ws, capabilities.REMINDER_CREATE, args)
    assert (res.outcome, res.reason) == ("denied", "read_only_grant")

    # L2: recommend-only creates a pending approval, does not execute.
    capabilities.save_grant(session, owner, ws, capabilities.REMINDER_CREATE, enabled=True, grant_level="L2",
                            fresh_auth=True)
    res = capabilities.execute(session, owner, ws, capabilities.REMINDER_CREATE, args)
    assert (res.outcome, res.reason) == ("approval_required", "recommend_only")
    assert res.approval_id is not None
    assert session.scalars(select(Reminder)).all() == []

    # L3: requires owner-approved, exact-argument, single-use approval.
    capabilities.save_grant(session, owner, ws, capabilities.REMINDER_CREATE, enabled=True, grant_level="L3",
                            fresh_auth=True)
    pending_res = capabilities.execute(session, owner, ws, capabilities.REMINDER_CREATE, args)
    assert (pending_res.outcome, pending_res.reason) == ("approval_required", "approval_required")
    aid, nonce = pending_res.approval_id, pending_res.approval_nonce
    assert aid is not None and nonce is not None

    # Unapproved request cannot execute.
    unapproved = capabilities.execute(session, owner, ws, capabilities.REMINDER_CREATE, args,
                                      approval_id=aid, approval_nonce=nonce)
    assert (unapproved.outcome, unapproved.reason) == ("rejected", "invalid_approval")

    # Approving requires fresh sign-in.
    with pytest.raises(capabilities.PolicyError):
        capabilities.decide_approval(session, owner, ws, aid, approve=True, fresh_auth=False)

    # Owner approves with fresh auth.
    capabilities.decide_approval(session, owner, ws, aid, approve=True, fresh_auth=True)

    # Modified argument rejected!
    tampered = capabilities.execute(session, owner, ws, capabilities.REMINDER_CREATE,
                                    {**args, "title": "Wire money instead"},
                                    approval_id=aid, approval_nonce=nonce)
    assert (tampered.outcome, tampered.reason) == ("rejected", "invalid_approval")

    # Wrong nonce or wrong owner rejected!
    assert capabilities.execute(session, owner, ws, capabilities.REMINDER_CREATE, args,
                                approval_id=aid, approval_nonce="wrong-nonce").reason == "invalid_approval"
    capabilities.save_grant(session, other, other_ws, capabilities.REMINDER_CREATE, enabled=True, grant_level="L3",
                            fresh_auth=True)
    assert capabilities.execute(session, other, other_ws, capabilities.REMINDER_CREATE, args,
                                approval_id=aid, approval_nonce=nonce).reason == "invalid_approval"

    # Exact match succeeds once!
    ok = capabilities.execute(session, owner, ws, capabilities.REMINDER_CREATE, args,
                              approval_id=aid, approval_nonce=nonce)
    assert ok.outcome == "ok" and ok.data["title"] == "Submit quarterly report"

    # Replay of consumed approval rejected!
    replay = capabilities.execute(session, owner, ws, capabilities.REMINDER_CREATE, args,
                                  approval_id=aid, approval_nonce=nonce)
    assert (replay.outcome, replay.reason) == ("rejected", "invalid_approval")

    # Expired approval rejected!
    expired_approval = capabilities.request_approval(session, owner, ws, capabilities.REMINDER_CREATE, args,
                                                     ttl=timedelta(seconds=-5))
    with pytest.raises(capabilities.PolicyError, match="expired"):
        capabilities.decide_approval(session, owner, ws, expired_approval.id, approve=True, fresh_auth=True)

    # L4: bounded preauthorization executes without per-action approval.
    capabilities.save_grant(session, owner, ws, capabilities.REMINDER_CREATE, enabled=True, grant_level="L4",
                            fresh_auth=True)
    auto = capabilities.execute(session, owner, ws, capabilities.REMINDER_CREATE, {**args, "title": "Auto reminder"})
    assert auto.outcome == "ok" and auto.data["title"] == "Auto reminder"


def test_mcp_weather_tool_and_post_restore_revocation(session, monkeypatch):
    owner = make_owner(session)
    ws = services.personal_workspace(session, owner)
    session.commit()

    # Off by default.
    denied = mcp_tools.weather_for("owner", mcp_tools.clean_fields({}, mcp_tools.DECLARED[mcp_tools.WEATHER]),
                                   fetcher=mock_fetcher({"api.open-meteo.com": OPEN_METEO_OK}))
    assert denied["available"] is False

    # Enable grant and verify tool returns forecast.
    capabilities.save_grant(session, owner, ws, capabilities.WEATHER, enabled=True, grant_level="L1",
                            allowed_providers=["open-meteo"], terms_reviewed=True, fresh_auth=True)
    approval = capabilities.request_approval(session, owner, ws, capabilities.REMINDER_CREATE,
                                             {"title": "Pending", "due_at": "2099-01-01T00:00:00Z"})
    session.commit()

    ok = mcp_tools.weather_for("owner", mcp_tools.clean_fields({"days": 2}, mcp_tools.DECLARED[mcp_tools.WEATHER]),
                               days=2, fetcher=mock_fetcher({"api.open-meteo.com": OPEN_METEO_OK}))
    assert ok["available"] is True and ok["location"] == "Jakarta" and ok["current"]["temperature_c"] == 30.4

    # post-restore revokes capability grants and expires pending approvals.
    monkeypatch.setattr(cli, "schema_is_current", lambda _s: True)
    cli.post_restore(keep_credentials=True)
    session.expire_all()
    grant = session.scalar(select(CapabilityGrant).where(CapabilityGrant.owner_id == owner.id))
    assert grant is not None and grant.enabled is False and grant.grant_level == "L0" and grant.approved_at is None
    reloaded = session.get(CapabilityApproval, approval.id)
    assert reloaded is not None and reloaded.status == "expired"


def test_console_capabilities_page_grants_and_approvals(session):
    owner = make_owner(session)
    ws = services.personal_workspace(session, owner)
    client = TestClient(app, base_url="https://testserver")
    login(client)

    page = client.get("/capabilities")
    assert page.status_code == 200 and "Local weather forecast" in page.text
    assert "Content-Security-Policy" in page.headers

    # Enabling without terms confirmation rejected.
    r = client.post("/capabilities/weather.forecast/grant", data={
        "csrf": csrf_of(page), "enabled": "on", "grant_level": "L1", "max_calls_per_hour": "20",
        "providers": ["open-meteo"], "location": "Bandung", "latitude": "-6.9175", "longitude": "107.6191",
    })
    assert "not saved" in r.text

    # Enabling with terms review + fresh login succeeds.
    r = client.post("/capabilities/weather.forecast/grant", data={
        "csrf": csrf_of(page), "enabled": "on", "grant_level": "L1", "max_calls_per_hour": "20",
        "providers": ["open-meteo", "met-no"], "location": "Bandung", "latitude": "-6.9175", "longitude": "107.6191",
        "terms_reviewed": "on",
    })
    assert "Saved grant for Local weather forecast." in r.text and "Bandung" in r.text

    # Enable L3 reminder creation and approve + execute one pending approval through the console.
    r = client.post("/capabilities/reminders.create/grant", data={
        "csrf": csrf_of(page), "enabled": "on", "grant_level": "L3", "max_calls_per_hour": "10",
    })
    assert "Saved grant for Create a reminder." in r.text

    due = (utcnow() + timedelta(days=2)).isoformat(timespec="seconds").replace("+00:00", "Z")
    pending = capabilities.request_approval(
        session, owner, ws, capabilities.REMINDER_CREATE,
        {"title": "Check passport", "due_at": due, "recurrence": "none", "notes": ""},
    )
    session.commit()

    page = client.get("/capabilities")
    assert "Check passport" in page.text
    r = client.post(f"/capabilities/approvals/{pending.id}/decide",
                    data={"csrf": csrf_of(page), "decision": "approve"})
    assert "Approval approved." in r.text

    page = client.get("/capabilities")
    r = client.post(f"/capabilities/approvals/{pending.id}/execute", data={"csrf": csrf_of(page)})
    assert "Executed reminders.create using single-use approval." in r.text
    assert session.scalars(select(CapabilityExecution)).all()
    assert any(rem.title == "Check passport" for rem in session.scalars(select(Reminder)))
