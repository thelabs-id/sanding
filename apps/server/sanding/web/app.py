"""Authenticated owner console and health endpoints (UI-01).

Run: uvicorn sanding.web.app:app
"""

import secrets
import time
from datetime import time as dtime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, text
from starlette.middleware.sessions import SessionMiddleware

from .. import security, services
from ..config import settings
from ..db import session_factory
from ..models import Heartbeat, Owner
from ..scheduling import utcnow
from ..timefmt import input_value, label

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.globals.update(label=label, input_value=input_value)

app = FastAPI(title="Sanding", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

_cfg = settings()
if not _cfg.secret_key:
    raise RuntimeError("SANDING_SECRET_KEY is not configured.")
app.add_middleware(SessionMiddleware, secret_key=_cfg.secret_key, session_cookie="sanding_session",
                   max_age=_cfg.session_hours * 3600, same_site="strict", https_only=_cfg.cookie_secure)

SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'none'; "
                               "form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}
_ip_failures: dict[str, list[float]] = {}
IP_WINDOW, IP_LIMIT = 900, 20


@app.middleware("http")
async def headers(request: Request, call_next):
    response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    if request.url.path not in ("/healthz", "/readyz") and not request.url.path.startswith("/static"):
        response.headers["Cache-Control"] = "no-store"
    return response


def db():
    session = session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


class LoginRequired(Exception):
    pass


@app.exception_handler(LoginRequired)
async def to_login(request: Request, _):
    return RedirectResponse("/login", status_code=303)


def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = request.session["csrf"] = secrets.token_urlsafe(32)
    return token


def check_csrf(request: Request, token: str) -> None:
    expected = request.session.get("csrf", "")
    if not expected or not secrets.compare_digest(expected, token or ""):
        raise HTTPException(403, "Invalid form token. Reload the page and try again.")
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.url.netloc:
        raise HTTPException(403, "Cross-origin form submission rejected.")


def current_owner(request: Request, session=Depends(db)) -> Owner:
    owner_id, auth_at = request.session.get("owner_id"), request.session.get("auth_at", 0)
    if not owner_id or time.time() - auth_at > _cfg.session_hours * 3600:
        request.session.clear()
        raise LoginRequired()
    owner = session.get(Owner, owner_id)
    if owner is None:
        request.session.clear()
        raise LoginRequired()
    return owner


def page(request: Request, name: str, **context):
    context.setdefault("flash", request.session.pop("flash", None))
    return templates.TemplateResponse(request, name, {"csrf": csrf_token(request), **context})


def flash(request: Request, message: str, kind: str = "ok") -> None:
    request.session["flash"] = {"message": message, "kind": kind}


def back(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def ip_throttled(ip: str) -> bool:
    now = time.time()
    recent = [t for t in _ip_failures.get(ip, []) if now - t < IP_WINDOW]
    _ip_failures[ip] = recent
    return len(recent) >= IP_LIMIT


def ip_failed(ip: str) -> None:
    _ip_failures.setdefault(ip, []).append(time.time())


# --- Health ------------------------------------------------------------------

@app.get("/healthz")
def healthz():
    return {"status": "ok"}


@app.get("/readyz")
def readyz(session=Depends(db)):
    try:
        session.execute(text("select 1"))
    except Exception:
        return JSONResponse({"status": "unavailable"}, status_code=503)
    worker = session.get(Heartbeat, "worker")
    fresh = bool(worker and utcnow() - worker.beat_at < timedelta(minutes=2))
    return {"status": "ok", "worker": "ok" if fresh else "stale"}


# --- Authentication --------------------------------------------------------------

@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    request.session.pop("owner_id", None)
    return page(request, "login.html")


@app.post("/login")
def login(request: Request, username: str = Form(""), password: str = Form(""), csrf: str = Form(""),
          session=Depends(db)):
    check_csrf(request, csrf)
    ip = client_ip(request)
    if ip_throttled(ip):
        return page(request, "login.html", error="Too many attempts. Try again later.")
    owner = session.scalar(select(Owner).where(Owner.username == username.strip()))
    ok = security.verify_password(owner.password_hash if owner else None, password)
    if owner and security.is_locked(owner):
        ok = False
    if not ok:
        ip_failed(ip)
        if owner:
            security.record_failure(owner)
            services.audit(session, actor="owner", action="auth.password", outcome="denied", owner_id=owner.id)
        return page(request, "login.html", error="Incorrect username or password, or the account is locked.")
    request.session.clear()
    request.session["pending_owner"] = str(owner.id)
    request.session["pending_at"] = time.time()
    return back("/login/mfa")


@app.get("/login/mfa", response_class=HTMLResponse)
def mfa_form(request: Request):
    if not request.session.get("pending_owner"):
        return back("/login")
    return page(request, "mfa.html")


@app.post("/login/mfa")
def mfa(request: Request, code: str = Form(""), csrf: str = Form(""), session=Depends(db)):
    check_csrf(request, csrf)
    pending, started = request.session.get("pending_owner"), request.session.get("pending_at", 0)
    if not pending or time.time() - started > 300:
        request.session.clear()
        return back("/login")
    owner = session.get(Owner, pending)
    if owner is None or security.is_locked(owner) or not security.verify_totp(owner, code):
        ip_failed(client_ip(request))
        if owner:
            security.record_failure(owner)
            services.audit(session, actor="owner", action="auth.mfa", outcome="denied", owner_id=owner.id)
        return page(request, "mfa.html", error="That code is not valid. Use a new code from your authenticator.")
    security.record_success(owner)
    services.audit(session, actor="owner", action="auth.login", owner_id=owner.id)
    request.session.clear()
    request.session.update(owner_id=str(owner.id), auth_at=time.time(), csrf=secrets.token_urlsafe(32))
    return back("/")


@app.post("/logout")
def logout(request: Request, csrf: str = Form("")):
    check_csrf(request, csrf)
    request.session.clear()
    return back("/login")


# --- Pages -----------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, owner=Depends(current_owner), session=Depends(db)):
    connector = session.get(Heartbeat, "mcp_connector")
    worker = session.get(Heartbeat, "worker")
    return page(request, "dashboard.html", owner=owner, due=services.due_now(session, owner),
                upcoming=services.upcoming(session, owner, within=timedelta(days=7), limit=10),
                recent=services.recent_occurrences(session, owner, limit=10), connector=connector, worker=worker,
                worker_fresh=bool(worker and utcnow() - worker.beat_at < timedelta(minutes=2)),
                last_tool=services.last_audit(session, owner, "tool.sanding_reminders"),
                profile=services.active_profile(session, owner))


@app.get("/reminders", response_class=HTMLResponse)
def reminders(request: Request, owner=Depends(current_owner), session=Depends(db)):
    return page(request, "reminders.html", owner=owner, reminders=services.list_reminders(session, owner),
                editing=None)


def _reminder_form(owner, title, notes, due_local, recurrence, speak_in_quiet_hours):
    return dict(title=title, notes=notes, due_at=services.parse_local(due_local, owner.timezone),
                recurrence=recurrence, speak_in_quiet_hours=speak_in_quiet_hours == "on")


@app.post("/reminders")
def create_reminder(request: Request, title: str = Form(""), notes: str = Form(""), due_local: str = Form(""),
                    recurrence: str = Form("none"), speak_in_quiet_hours: str = Form(""), csrf: str = Form(""),
                    owner=Depends(current_owner), session=Depends(db)):
    check_csrf(request, csrf)
    try:
        services.create_reminder(session, owner, **_reminder_form(owner, title, notes, due_local, recurrence,
                                                                  speak_in_quiet_hours))
    except ValueError as error:
        flash(request, str(error), "error")
        return back("/reminders")
    flash(request, "Reminder created.")
    return back("/reminders")


@app.get("/reminders/{reminder_id}", response_class=HTMLResponse)
def edit_reminder_form(request: Request, reminder_id: str, owner=Depends(current_owner), session=Depends(db)):
    try:
        reminder = services.get_reminder(session, owner, reminder_id)
    except (services.NotFound, ValueError):
        raise HTTPException(404, "Reminder not found.")
    return page(request, "reminders.html", owner=owner, reminders=services.list_reminders(session, owner),
                editing=reminder)


@app.post("/reminders/{reminder_id}")
def edit_reminder(request: Request, reminder_id: str, title: str = Form(""), notes: str = Form(""),
                  due_local: str = Form(""), recurrence: str = Form("none"), speak_in_quiet_hours: str = Form(""),
                  csrf: str = Form(""), owner=Depends(current_owner), session=Depends(db)):
    check_csrf(request, csrf)
    try:
        services.update_reminder(session, owner, reminder_id, **_reminder_form(owner, title, notes, due_local,
                                                                               recurrence, speak_in_quiet_hours))
    except services.NotFound:
        raise HTTPException(404, "Reminder not found.")
    except ValueError as error:
        flash(request, str(error), "error")
        return back(f"/reminders/{reminder_id}")
    flash(request, "Reminder updated.")
    return back("/reminders")


@app.post("/reminders/{reminder_id}/cancel")
def cancel_reminder(request: Request, reminder_id: str, csrf: str = Form(""), owner=Depends(current_owner),
                    session=Depends(db)):
    check_csrf(request, csrf)
    try:
        services.cancel_reminder(session, owner, reminder_id)
    except (services.NotFound, ValueError):
        raise HTTPException(404, "Reminder not found.")
    flash(request, "Reminder cancelled, along with any pending occurrences.")
    return back("/reminders")


@app.post("/occurrences/{occurrence_id}/acknowledge")
def acknowledge(request: Request, occurrence_id: str, csrf: str = Form(""), owner=Depends(current_owner),
                session=Depends(db)):
    check_csrf(request, csrf)
    try:
        services.acknowledge(session, owner, occurrence_id)
    except (services.NotFound, ValueError):
        raise HTTPException(404, "Occurrence not found.")
    return back("/")


@app.get("/identity", response_class=HTMLResponse)
def identity(request: Request, owner=Depends(current_owner), session=Depends(db)):
    return page(request, "identity.html", owner=owner, profile=services.active_profile(session, owner),
                history=services.profile_history(session, owner))


@app.post("/identity")
async def save_identity(request: Request, owner=Depends(current_owner), session=Depends(db)):
    form = await request.form()
    check_csrf(request, str(form.get("csrf", "")))
    try:
        profile = services.save_profile(session, owner, dict(form), note=str(form.get("note", "")))
    except (ValueError, TypeError) as error:
        flash(request, str(error), "error")
        return back("/identity")
    flash(request, f"Saved identity version {profile.version}. It applies from the next conversation turn.")
    return back("/identity")


@app.post("/identity/rollback/{version}")
def rollback_identity(request: Request, version: int, csrf: str = Form(""), owner=Depends(current_owner),
                      session=Depends(db)):
    check_csrf(request, csrf)
    try:
        profile = services.rollback_profile(session, owner, version)
    except services.NotFound:
        raise HTTPException(404, "Version not found.")
    flash(request, f"Restored version {version} as version {profile.version}.")
    return back("/identity")


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, owner=Depends(current_owner)):
    return page(request, "settings.html", owner=owner)


@app.post("/settings")
def save_settings(request: Request, timezone: str = Form(""), quiet_start: str = Form(""), quiet_end: str = Form(""),
                  robot_reminder_access: str = Form(""), csrf: str = Form(""), owner=Depends(current_owner),
                  session=Depends(db)):
    check_csrf(request, csrf)
    try:
        owner.timezone = services.check_timezone(timezone.strip())
        owner.quiet_start = dtime.fromisoformat(quiet_start)
        owner.quiet_end = dtime.fromisoformat(quiet_end)
    except ValueError as error:
        flash(request, str(error), "error")
        return back("/settings")
    access = robot_reminder_access == "on"
    changed = access != owner.robot_reminder_access
    owner.robot_reminder_access = access
    services.audit(session, actor="owner", action="settings.update", owner_id=owner.id,
                   robot_reminder_access=access, robot_access_changed=changed)
    flash(request, "Settings saved.")
    return back("/settings")


@app.get("/audit", response_class=HTMLResponse)
def audit_page(request: Request, owner=Depends(current_owner), session=Depends(db)):
    return page(request, "audit.html", owner=owner, events=services.recent_audit(session, owner))
