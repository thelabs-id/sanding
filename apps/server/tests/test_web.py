import re
import time

import pyotp
import pytest
from fastapi.testclient import TestClient

from sanding.web.app import app

from .conftest import PASSWORD, TOTP_SECRET, make_owner


def csrf_of(response):
    return re.search(r'name="csrf" value="([^"]+)"', response.text).group(1)


@pytest.fixture
def client():
    return TestClient(app, base_url="https://testserver")


def login(client, code=None):
    page = client.get("/login")
    r = client.post("/login", data={"username": "owner", "password": PASSWORD, "csrf": csrf_of(page)},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login/mfa"
    mfa = client.get("/login/mfa")
    return client.post("/login/mfa", data={"code": code or pyotp.TOTP(TOTP_SECRET).now(), "csrf": csrf_of(mfa)},
                       follow_redirects=False)


def test_health(client):
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").json()["status"] == "ok"


def test_console_requires_login(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_password_alone_is_not_enough(client, session):
    make_owner(session)
    page = client.get("/login")
    client.post("/login", data={"username": "owner", "password": PASSWORD, "csrf": csrf_of(page)})
    assert client.get("/", follow_redirects=False).status_code == 303


def test_login_with_mfa_and_create_reminder(client, session):
    make_owner(session)
    assert login(client).headers["location"] == "/"
    page = client.get("/reminders")
    assert page.status_code == 200 and "Content-Security-Policy" in page.headers
    r = client.post("/reminders", data={"title": "Call mum", "notes": "", "due_local": "2099-01-01T09:00",
                                        "recurrence": "weekly", "csrf": csrf_of(page)})
    assert "Call mum" in r.text and "Reminder created." in r.text


def test_totp_code_cannot_be_replayed(client, session):
    make_owner(session)
    code = pyotp.TOTP(TOTP_SECRET).now()
    assert login(client, code).headers["location"] == "/"
    other = TestClient(app, base_url="https://testserver")
    r = login(other, code)
    assert r.status_code == 200 and "not valid" in r.text


def test_wrong_password_rejected_and_csrf_enforced(client, session):
    make_owner(session)
    page = client.get("/login")
    r = client.post("/login", data={"username": "owner", "password": "wrong password!!", "csrf": csrf_of(page)})
    assert "Incorrect" in r.text
    assert client.post("/login", data={"username": "owner", "password": PASSWORD, "csrf": "forged"}).status_code == 403


def test_form_post_without_csrf_rejected(client, session):
    make_owner(session)
    login(client)
    r = client.post("/reminders", data={"title": "x", "due_local": "2099-01-01T09:00", "csrf": "nope"})
    assert r.status_code == 403


def test_same_origin_post_accepted_and_foreign_origin_rejected(client, session):
    make_owner(session)
    page = client.get("/login")
    assert page.headers["Referrer-Policy"] == "same-origin"  # browsers send Origin: null under no-referrer
    data = {"username": "owner", "password": PASSWORD, "csrf": csrf_of(page)}
    assert client.post("/login", data=data, headers={"Origin": "https://evil.example"}).status_code == 403
    r = client.post("/login", data=data, headers={"Origin": "https://testserver"}, follow_redirects=False)
    assert r.status_code == 303



def test_logout_revokes_a_copied_session_cookie(client, session):
    make_owner(session)
    login(client)
    stolen = client.cookies.get("sanding_session")
    page = client.get("/")
    client.post("/logout", data={"csrf": csrf_of(page)})
    thief = TestClient(app, base_url="https://testserver", cookies={"sanding_session": stolen})
    assert thief.get("/", follow_redirects=False).status_code == 303


def test_password_reset_revokes_sessions_and_pending_mfa(client, session):
    from sanding import security
    from sanding.models import Owner
    owner = make_owner(session)
    login(client)
    other = TestClient(app, base_url="https://testserver")
    page = other.get("/login")
    other.post("/login", data={"username": "owner", "password": PASSWORD, "csrf": csrf_of(page)})
    owner = session.get(Owner, owner.id)
    security.revoke_sessions(owner)
    session.commit()
    assert client.get("/", follow_redirects=False).status_code == 303
    mfa = other.get("/login/mfa")
    r = other.post("/login/mfa", data={"code": pyotp.TOTP(TOTP_SECRET).now(), "csrf": csrf_of(mfa)},
                   follow_redirects=False)
    assert r.headers["location"] == "/login"


def test_origin_scheme_must_match(client, session):
    make_owner(session)
    page = client.get("/login")
    data = {"username": "owner", "password": PASSWORD, "csrf": csrf_of(page)}
    assert client.post("/login", data=data, headers={"Origin": "http://testserver"}).status_code == 403


def test_full_width_digits_are_rejected_cleanly(client, session):
    make_owner(session)
    page = client.get("/login")
    client.post("/login", data={"username": "owner", "password": PASSWORD, "csrf": csrf_of(page)})
    mfa = client.get("/login/mfa")
    r = client.post("/login/mfa", data={"code": "１２３４５６", "csrf": csrf_of(mfa)})
    assert r.status_code == 200 and "not valid" in r.text


def test_invalid_settings_change_nothing_and_access_needs_approval(client, session):
    from sanding.models import Owner
    owner = make_owner(session)
    login(client)
    page = client.get("/settings")
    base = {"timezone": "Asia/Jakarta", "quiet_start": "22:00", "quiet_end": "07:00", "csrf": csrf_of(page)}
    client.post("/settings", data={**base, "timezone": "Europe/London", "quiet_end": "bad"})
    client.post("/settings", data={**base, "robot_reminder_access": "on"})
    session.expire_all()
    owner = session.get(Owner, owner.id)
    assert owner.timezone == "Asia/Jakarta" and not owner.robot_reminder_access
    client.post("/settings", data={**base, "robot_reminder_access": "on", "robot_terms_reviewed": "on"})
    session.expire_all()
    owner = session.get(Owner, owner.id)
    assert owner.robot_reminder_access and owner.robot_access_approved_at is not None


def test_mfa_is_ip_throttled(client, session):
    import time as _t
    from sanding.web import app as web
    make_owner(session)
    page = client.get("/login")
    client.post("/login", data={"username": "owner", "password": PASSWORD, "csrf": csrf_of(page)})
    web._ip_failures["testclient"] = [_t.time()] * web.IP_LIMIT
    try:
        mfa = client.get("/login/mfa")
        r = client.post("/login/mfa", data={"code": pyotp.TOTP(TOTP_SECRET).now(), "csrf": csrf_of(mfa)})
        assert "Too many attempts" in r.text
    finally:
        web._ip_failures.clear()


def test_post_restore_revokes_sessions_access_and_credentials(client, session, monkeypatch):
    from sanding import cli
    from sanding.models import Owner
    owner = make_owner(session, robot_access=True)
    login(client)
    monkeypatch.setattr(cli, "schema_is_current", lambda s: True)
    cli.post_restore()
    session.expire_all()
    owner = session.get(Owner, owner.id)
    assert not owner.robot_reminder_access and owner.robot_access_approved_at is None
    assert client.get("/", follow_redirects=False).status_code == 303
    other = TestClient(app, base_url="https://testserver")
    page = other.get("/login")
    r = other.post("/login", data={"username": "owner", "password": PASSWORD, "csrf": csrf_of(page)})
    assert "Incorrect" in r.text  # the restored password no longer works


def test_post_restore_can_keep_credentials_and_refuses_old_schema(client, session, monkeypatch):
    import pytest as _pytest
    from sanding import cli
    make_owner(session)
    monkeypatch.setattr(cli, "schema_is_current", lambda s: False)
    with _pytest.raises(SystemExit):
        cli.post_restore()
    monkeypatch.setattr(cli, "schema_is_current", lambda s: True)
    cli.post_restore(keep_credentials=True)
    assert login(client).headers["location"] == "/"


def test_identity_save_through_the_form(client, session):
    make_owner(session)
    login(client)
    page = client.get("/identity")
    data = {"name": "Ayu", "locale": "id", "voice_ref": "", "tone": "warm", "humor": "42", "curiosity": "50",
            "formality": "40", "verbosity": "30", "proactivity": "30", "note": "test", "csrf": csrf_of(page)}
    r = client.post("/identity", data=data)
    assert "Saved identity version 2" in r.text and "Ayu" in r.text


def test_every_page_renders_for_a_new_owner(client, session):
    make_owner(session)
    login(client)
    for path in ("/", "/reminders", "/identity", "/settings", "/audit"):
        r = client.get(path)
        assert r.status_code == 200 and "style=" not in r.text and "<script" not in r.text


def test_cli_module_runs_as_a_script():
    import subprocess
    import sys
    result = subprocess.run([sys.executable, "-m", "sanding.cli", "--help"], capture_output=True, text=True)
    assert result.returncode == 0 and "post-restore" in result.stdout


def test_title_only_edit_through_the_form_keeps_the_schedule(client, session):
    from sanding.models import Reminder
    make_owner(session)
    login(client)
    page = client.get("/reminders")
    client.post("/reminders", data={"title": "Gym", "due_local": "2099-01-01T09:00", "recurrence": "weekly",
                                    "csrf": csrf_of(page)})
    reminder = session.scalars(__import__("sqlalchemy").select(Reminder)).one()
    before = reminder.next_due_at
    form = client.get(f"/reminders/{reminder.id}")
    shown = re.search(r'name="shown_due" value="([^"]+)"', form.text).group(1)
    client.post(f"/reminders/{reminder.id}", data={"title": "Gym, legs", "due_local": shown, "recurrence": "weekly",
                                                   "shown_due": shown, "shown_recurrence": "weekly",
                                                   "csrf": csrf_of(form)})
    session.expire_all()
    reminder = session.get(Reminder, reminder.id)
    assert reminder.title == "Gym, legs" and reminder.next_due_at == before
