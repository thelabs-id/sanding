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

