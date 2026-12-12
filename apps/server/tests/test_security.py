"""Release-gate security fixes (docs/SECURITY-REVIEW.md)."""

import logging

import pyotp
import pytest

from sanding import mcp_connector, measures, services
from sanding.mcp_tools import CallBudget
from sanding.models import VoiceTrial, Workspace
from sanding.web import app as web
from sanding.web.serve import default_gateway

from .conftest import PASSWORD, TOTP_SECRET, make_owner
from .test_web import client, csrf_of, login  # noqa: F401 (fixture)


@pytest.fixture(autouse=True)
def fresh_throttle():
    web._ip_failures.clear()
    yield
    web._ip_failures.clear()


def wrong_password(client, n):
    for _ in range(n):
        page = client.get("/login")
        client.post("/login", data={"username": "owner", "password": "not the password", "csrf": csrf_of(page)})
        web._ip_failures.clear()          # as if each attempt came from a new address


def test_wrong_passwords_never_lock_the_owner_out(client, session):
    owner = make_owner(session)
    wrong_password(client, 25)
    session.refresh(owner)
    assert owner.locked_until is None and owner.failed_logins == 0
    assert login(client).headers["location"] == "/"     # the real owner still gets in


def test_wrong_codes_lock_and_attempts_while_locked_do_not_extend(client, session):
    owner = make_owner(session)
    page = client.get("/login")
    client.post("/login", data={"username": "owner", "password": PASSWORD, "csrf": csrf_of(page)})
    for _ in range(5):
        mfa = client.get("/login/mfa")
        client.post("/login/mfa", data={"code": "000000", "csrf": csrf_of(mfa)})
        web._ip_failures.clear()
    session.refresh(owner)
    locked_until = owner.locked_until
    assert locked_until is not None
    for _ in range(5):
        mfa = client.get("/login/mfa")
        client.post("/login/mfa", data={"code": pyotp.TOTP(TOTP_SECRET).now(), "csrf": csrf_of(mfa)})
        web._ip_failures.clear()
    session.refresh(owner)
    assert owner.locked_until == locked_until and owner.failed_logins == 0


def test_opening_the_login_page_keeps_a_signed_in_session(client, session):
    make_owner(session)
    login(client)
    r = client.get("/login", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert client.get("/", follow_redirects=False).status_code == 200


def settings_form(client, **extra):
    page = client.get("/settings")
    return {"timezone": "Asia/Jakarta", "quiet_start": "22:00", "quiet_end": "07:00", "csrf": csrf_of(page), **extra}


def test_granting_vendor_access_needs_a_recent_sign_in(client, session, monkeypatch):
    owner = make_owner(session)
    login(client)
    grant = {"robot_memory_access": "on", "robot_memory_terms_reviewed": "on"}
    monkeypatch.setattr(web, "GRANT_FRESH_SECONDS", -1)                # the sign-in is now too old
    r = client.post("/settings", data=settings_form(client, **grant))
    assert "recent sign-in" in r.text
    session.refresh(owner)
    assert not owner.robot_memory_access and owner.robot_memory_approved_at is None
    monkeypatch.setattr(web, "GRANT_FRESH_SECONDS", 900)
    client.post("/settings", data=settings_form(client, **grant))
    session.refresh(owner)
    assert owner.robot_memory_access and owner.robot_memory_approved_at is not None


def test_a_stale_settings_form_cannot_reuse_a_withdrawn_approval(client, session):
    owner = make_owner(session, memory_access=True)
    login(client)
    stale = settings_form(client, robot_memory_access="on")            # loaded while access was approved
    owner.robot_memory_access, owner.robot_memory_approved_at = False, None   # withdrawn elsewhere
    session.commit()
    r = client.post("/settings", data=stale)
    assert "data terms before turning on" in r.text
    session.refresh(owner)
    assert not owner.robot_memory_access and owner.robot_memory_approved_at is None


def test_the_access_log_never_keeps_query_strings():
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                               ("1.2.3.4:5", "GET", "/memory?q=my+secret+habit", "1.1", 200), None)
    assert web.QuietHealthProbes().filter(record)
    assert "secret" not in record.getMessage() and "/memory" in record.getMessage()


def test_unexpected_errors_are_generic_and_keep_the_headers(session, monkeypatch):
    from fastapi.testclient import TestClient

    make_owner(session)
    monkeypatch.setattr(web, "page", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("owner@example.com")))
    r = TestClient(web.app, base_url="https://testserver", raise_server_exceptions=False).get("/login")
    assert r.status_code == 500 and "example.com" not in r.text
    assert r.headers["Content-Security-Policy"] and r.headers["Cache-Control"] == "no-store"


def test_the_robot_call_budget_refuses_before_any_work():
    now = [0.0]
    budget = CallBudget(per_minute=3, per_day=5, clock=lambda: now[0])
    assert [budget.allow() for _ in range(4)] == [True, True, True, False]
    assert budget.report_due() == 1 and budget.report_due() == 0      # reported at most once a minute
    now[0] = 61
    assert [budget.allow() for _ in range(3)] == [True, True, False]  # 5 a day in all
    now[0] = 86400 + 1
    assert budget.allow()


@pytest.mark.parametrize(("frame", "expected"), [
    ('{"jsonrpc":"2.0",\n "id":1,"method":"ping"}', b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n'),
    (b'[{"jsonrpc":"2.0","id":2}]', b'[{"jsonrpc":"2.0","id":2}]\n'),
    ('{"a":1}\n{"b":2}', None),          # two records in one frame: dropped, never split
    (b"\xff\xfe", None), ('"text"', None), ("", None),
])
def test_the_relay_forwards_one_json_record_per_frame(frame, expected):
    assert mcp_connector.one_line(frame) == expected


def test_forwarded_addresses_are_trusted_only_from_the_gateway(tmp_path):
    table = tmp_path / "route"
    table.write_text("Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
                     "eth0\t00000000\t010013AC\t0003\t0\t0\t0\t00000000\n"
                     "eth0\t000013AC\t00000000\t0001\t0\t0\t0\t0000FFFF\n")
    assert default_gateway(str(table)) == "172.19.0.1"
    table.write_text("Iface\tDestination\tGateway\tFlags\n")
    assert default_gateway(str(table)) is None


def test_voice_trials_stay_in_the_personal_workspace(session):
    owner = make_owner(session)
    other = Workspace(owner_id=owner.id, name="Work", kind="company")
    session.add(other)
    session.flush()
    elsewhere = measures.add_trial(session, owner, other.id, "en", "2.5", True, "")
    mine = measures.add_trial(session, owner, services.personal_workspace(session, owner).id, "en", "3.0", True, "")
    session.commit()
    assert [t.id for t in measures.recent_trials(session, owner)] == [mine.id]
    assert not measures.delete_trial(session, owner, elsewhere.id)
    assert session.get(VoiceTrial, elsewhere.id) is not None
