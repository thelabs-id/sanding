"""Authenticated owner console and health endpoints (UI-01).

Run: uvicorn sanding.web.app:app
"""

import hashlib
import logging
import mimetypes
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from .. import capabilities, logsafe, measures, memory, search, security, services, weather
from ..config import settings
from ..db import session_factory
from ..models import Heartbeat, Owner
from ..scheduling import in_quiet_hours, utcnow
from ..timefmt import clock, dateline, day, edit_value, input_value, label, local, part_of_day, phrase, when, zone

HERE = Path(__file__).parent
mimetypes.add_type("font/woff2", ".woff2")
templates = Jinja2Templates(directory=HERE / "templates")


log = logging.getLogger("sanding.web")


class QuietHealthProbes(logging.Filter):
    """Keep successful /healthz and /readyz probes (container healthcheck, worker uptime probe) out of the
    access log; failed probes and every other request are still logged."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5:
            path, status = str(args[2]).split("?", 1)[0], args[4]
            # Query strings can carry personal data (memory searches): the journal keeps the path only.
            record.args = (*args[:2], path, *args[3:])
            return not (path in ("/healthz", "/readyz") and status == 200)
        return True


logging.getLogger("uvicorn.access").addFilter(QuietHealthProbes())
# Uvicorn logs unhandled errors (after the generic 500 page) with their text, which can quote personal data.
logsafe.install(logging.getLogger("uvicorn.error"), log)
templates.env.globals.update(label=label, input_value=input_value, clock=clock, day=day, when=when, zone=zone,
                             phrase=phrase, edit_value=edit_value)
NAV = (("/", "Today"), ("/reminders", "Reminders"), ("/memory", "Memory"), ("/capabilities", "Capabilities"),
       ("/identity", "Companion"), ("/settings", "Settings"), ("/measurements", "Measurements"), ("/audit", "Audit"))
RECURRENCE_TEXT = {"none": "Once", "daily": "Every day", "weekdays": "Weekdays", "weekly": "Every week"}
templates.env.globals.update(NAV=NAV, RECURRENCE_TEXT=RECURRENCE_TEXT)
# A content hash in the stylesheet link, so browsers fetch a changed stylesheet at once after a deploy.
templates.env.globals["STYLE_VERSION"] = hashlib.sha256((HERE / "static" / "style.css").read_bytes()).hexdigest()[:12]


def _minutes(moment: datetime, tz_name: str) -> int:
    value = local(moment, tz_name)
    return value.hour * 60 + value.minute


def day_ribbon(owner, now, marks) -> dict:
    """Geometry for the 24-hour ribbon (minutes 0-1440): quiet-hours bands, now, and today's reminders."""
    start = owner.quiet_start.hour * 60 + owner.quiet_start.minute
    end = owner.quiet_end.hour * 60 + owner.quiet_end.minute
    if start == end:
        bands = []
    elif start < end:
        bands = [(start, end - start)]
    else:  # wraps midnight
        bands = [(0, end), (start, 1440 - start)]
    today = local(now, owner.timezone).date()
    ticks = [{"x": _minutes(moment, owner.timezone), "title": f"{clock(moment, owner.timezone)} · {title}", "kind": kind}
             for moment, title, kind in marks if local(moment, owner.timezone).date() == today]
    return {"bands": bands, "now": _minutes(now, owner.timezone), "ticks": ticks,
            "quiet": f"{owner.quiet_start:%H:%M}–{owner.quiet_end:%H:%M}"}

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
_ip_lock = threading.Lock()
IP_WINDOW, IP_LIMIT = 900, 20
IP_TRACKED_MAX = 10_000
GRANT_FRESH_SECONDS = 15 * 60  # a new vendor data grant needs a sign-in this recent
# Argon2 verification is memory-hard; bound how many run at once so a burst cannot exhaust the container.
_password_checks = threading.BoundedSemaphore(2)


@app.middleware("http")
async def headers(request: Request, call_next):
    response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    if request.url.path not in ("/healthz", "/readyz") and not request.url.path.startswith("/static"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(Exception)
async def unexpected_error(request: Request, error: Exception):
    """Runs outside the header middleware: a generic page with the same headers, never error details."""
    log.error("unhandled error on %s %s: %s", request.method, request.url.path, type(error).__name__)
    return PlainTextResponse("Something went wrong. Try again.", status_code=500,
                             headers={**SECURITY_HEADERS, "Cache-Control": "no-store"})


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
    if origin is not None:
        sent = urlsplit(origin)
        if (sent.scheme, sent.netloc) != (request.url.scheme, request.url.netloc):
            raise HTTPException(403, "Cross-origin form submission rejected.")


def current_owner(request: Request, session: Session = Depends(db)) -> Owner:
    owner_id, auth_at = request.session.get("owner_id"), request.session.get("auth_at", 0)
    if not owner_id or time.time() - auth_at > _cfg.session_hours * 3600:
        request.session.clear()
        raise LoginRequired()
    owner = session.get(Owner, owner_id)
    if owner is None or request.session.get("epoch") != owner.session_epoch:
        request.session.clear()
        raise LoginRequired()
    return owner


def page(request: Request, name: str, **context):
    context.setdefault("flash", request.session.pop("flash", None))
    context.setdefault("path", request.url.path)
    return templates.TemplateResponse(request, name, {"csrf": csrf_token(request), **context})


def flash(request: Request, message: str, kind: str = "ok") -> None:
    request.session["flash"] = {"message": message, "kind": kind}


def back(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def ip_attempt(ip: str) -> float | None:
    """Count an attempt before checking it, so a burst in flight is limited too. None means throttled."""
    now = time.time()
    with _ip_lock:
        if ip not in _ip_failures and len(_ip_failures) >= IP_TRACKED_MAX:
            _make_room(now)  # address churn must not grow memory, nor block addresses already tracked
        recent = [t for t in _ip_failures.get(ip, []) if now - t < IP_WINDOW]
        if len(recent) >= IP_LIMIT:
            _ip_failures[ip] = recent
            return None
        recent.append(now)
        _ip_failures[ip] = recent
        return now


def _make_room(now: float) -> None:
    """Called with the lock held when a new address arrives at capacity: drop expired entries, then
    the longest-idle ones. Each address keeps its own quota; nobody is refused because others arrived."""
    for key in [k for k, stamps in _ip_failures.items() if not stamps or now - stamps[-1] >= IP_WINDOW]:
        del _ip_failures[key]
    excess = len(_ip_failures) - IP_TRACKED_MAX * 9 // 10
    if excess > 0:
        for key in sorted(_ip_failures, key=lambda k: _ip_failures[k][-1])[:excess]:
            del _ip_failures[key]


def ip_succeeded(ip: str, stamp: float) -> None:
    with _ip_lock:
        with_stamp = _ip_failures.get(ip, [])
        if stamp in with_stamp:
            with_stamp.remove(stamp)


def lock_owner_row(session: Session, owner_id: object) -> Owner | None:
    """Load the owner with a row lock, so failure counters and the TOTP step update atomically."""
    return session.scalar(select(Owner).where(Owner.id == owner_id).with_for_update()
                          .execution_options(populate_existing=True))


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
    return {"status": "ok", "worker": "ok" if fresh else "stale",
            "ledger": "ok" if memory.ledger_writable() else "unwritable"}


# --- Authentication --------------------------------------------------------------

@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    if request.session.get("owner_id"):  # read-only: signing out is a CSRF-protected POST
        return back("/")
    return page(request, "login.html")


@app.post("/login")
def login(request: Request, username: str = Form(""), password: str = Form(""), csrf: str = Form(""),
          session=Depends(db)):
    check_csrf(request, csrf)
    ip = client_ip(request)
    stamp = ip_attempt(ip)
    if stamp is None:
        return page(request, "login.html", error="Too many attempts. Try again later.")
    if not _password_checks.acquire(timeout=10):
        return page(request, "login.html", error="The server is busy. Try again in a moment.")
    try:
        owner_id = session.scalar(select(Owner.id).where(Owner.username == username.strip()[:64]))
        owner = lock_owner_row(session, owner_id) if owner_id else None
        if owner and security.is_locked(owner):
            ok = False  # locked: no password verification at all
        else:
            ok = security.verify_password(owner.password_hash if owner else None, password[:1024])
    finally:
        _password_checks.release()
    if not ok or owner is None:  # verify_password never accepts a missing owner
        # A wrong password never counts towards the account lock: anyone who knows the username could
        # otherwise keep the only owner locked out. Guessing is bounded by the per-address throttle,
        # Argon2 and the 12-character minimum, and a correct password still needs the second factor.
        if owner:
            services.audit(session, actor="owner", action="auth.password", outcome="denied", owner_id=owner.id)
        return page(request, "login.html", error="Incorrect username or password, or the account is locked.")
    ip_succeeded(ip, stamp)
    request.session.clear()
    request.session.update(pending_owner=str(owner.id), pending_at=time.time(), pending_epoch=owner.session_epoch)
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
    ip = client_ip(request)
    stamp = ip_attempt(ip)
    if stamp is None:
        return page(request, "mfa.html", error="Too many attempts. Try again later.")
    owner = lock_owner_row(session, pending)
    if owner is None or request.session.get("pending_epoch") != owner.session_epoch:
        request.session.clear()  # password changed, MFA reset or signed out everywhere since the password step
        return back("/login")
    locked = security.is_locked(owner)
    if locked or not security.verify_totp(owner, code):
        if not locked:  # attempts while locked neither count nor extend the lock
            security.record_failure(owner)
        services.audit(session, actor="owner", action="auth.mfa", outcome="denied", owner_id=owner.id)
        return page(request, "mfa.html", error="That code is not valid. Use a new code from your authenticator.")
    ip_succeeded(ip, stamp)
    security.record_success(owner)
    services.audit(session, actor="owner", action="auth.login", owner_id=owner.id)
    request.session.clear()
    request.session.update(owner_id=str(owner.id), auth_at=time.time(), epoch=owner.session_epoch,
                           csrf=secrets.token_urlsafe(32))
    return back("/")


@app.post("/logout")
def logout(request: Request, csrf: str = Form(""), session=Depends(db)):
    """Sign out everywhere: every issued session for this owner stops working."""
    check_csrf(request, csrf)
    owner_id = request.session.get("owner_id")
    owner = lock_owner_row(session, owner_id) if owner_id else None
    if owner is not None and request.session.get("epoch") == owner.session_epoch:
        security.revoke_sessions(owner)
        services.audit(session, actor="owner", action="auth.logout", owner_id=owner.id)
    request.session.clear()
    return back("/login")


# --- Pages -----------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, owner=Depends(current_owner), session=Depends(db)):
    now = utcnow()
    connector = session.get(Heartbeat, "mcp_connector")
    worker = session.get(Heartbeat, "worker")
    connector_fresh = bool(connector and now - connector.beat_at < timedelta(minutes=3))
    due = services.due_now(session, owner, now=now)
    upcoming = services.upcoming(session, owner, within=timedelta(days=7), limit=12, now=now)
    recent = services.recent_occurrences(session, owner, limit=8)
    marks = ([(occ.scheduled_at, rem.title, occ.state) for occ, rem in recent]
             + [(rem.next_due_at, rem.title, "upcoming") for rem in upcoming])
    groups: dict[str, list] = {}
    for rem in upcoming:
        groups.setdefault(day(rem.next_due_at, owner.timezone, now), []).append(rem)
    return page(request, "dashboard.html", owner=owner, now=now, due=due, upcoming=upcoming, groups=groups,
                recent=recent, connector=connector, connector_fresh=connector_fresh, worker=worker,
                worker_fresh=bool(worker and now - worker.beat_at < timedelta(minutes=2)),
                last_tool=services.last_audit(session, owner, "tool.sanding_reminders"),
                memory_pending=memory.count_pending(session, owner),
                profile=services.active_profile(session, owner), dateline=dateline(now, owner.timezone),
                part_of_day=part_of_day(now, owner.timezone), ribbon=day_ribbon(owner, now, marks),
                quiet_now=in_quiet_hours(now, owner.timezone, owner.quiet_start, owner.quiet_end))


@app.get("/reminders", response_class=HTMLResponse)
def reminders(request: Request, owner=Depends(current_owner), session=Depends(db)):
    return page(request, "reminders.html", owner=owner, reminders=services.list_reminders(session, owner),
                editing=None)


def _reminder_form(owner, title, notes, due_local, recurrence, speak_in_quiet_hours, hide_from_robot):
    due_at, wall = services.parse_local_with_wall(due_local, owner.timezone)
    return dict(title=title, notes=notes, due_at=due_at, wall=wall,
                recurrence=recurrence, speak_in_quiet_hours=speak_in_quiet_hours == "on",
                robot_visible=hide_from_robot != "on")


@app.post("/reminders")
def create_reminder(request: Request, title: str = Form(""), notes: str = Form(""), due_local: str = Form(""),
                    recurrence: str = Form("none"), speak_in_quiet_hours: str = Form(""),
                    hide_from_robot: str = Form(""), csrf: str = Form(""),
                    owner=Depends(current_owner), session=Depends(db)):
    check_csrf(request, csrf)
    try:
        services.create_reminder(session, owner, **_reminder_form(owner, title, notes, due_local, recurrence,
                                                                  speak_in_quiet_hours, hide_from_robot))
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
        raise HTTPException(404, "Reminder not found.") from None
    return page(request, "reminders.html", owner=owner, reminders=services.list_reminders(session, owner),
                editing=reminder)


@app.post("/reminders/{reminder_id}")
def edit_reminder(request: Request, reminder_id: str, title: str = Form(""), notes: str = Form(""),
                  due_local: str = Form(""), recurrence: str = Form("none"), speak_in_quiet_hours: str = Form(""),
                  hide_from_robot: str = Form(""), shown_due: str = Form(""), shown_recurrence: str = Form(""),
                  csrf: str = Form(""), owner=Depends(current_owner), session=Depends(db)):
    check_csrf(request, csrf)
    # The owner left the schedule exactly as the form showed it: keep it, whatever DST did to the display.
    untouched = bool(shown_due) and due_local == shown_due and recurrence == shown_recurrence
    try:
        services.update_reminder(session, owner, reminder_id, schedule_untouched=untouched, **_reminder_form(
            owner, title, notes, due_local, recurrence, speak_in_quiet_hours, hide_from_robot))
    except services.NotFound:
        raise HTTPException(404, "Reminder not found.") from None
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
        raise HTTPException(404, "Reminder not found.") from None
    flash(request, "Reminder cancelled, along with any pending occurrences.")
    return back("/reminders")


@app.post("/occurrences/{occurrence_id}/acknowledge")
def acknowledge(request: Request, occurrence_id: str, csrf: str = Form(""), owner=Depends(current_owner),
                session=Depends(db)):
    check_csrf(request, csrf)
    try:
        done = services.acknowledge(session, owner, occurrence_id)
    except (services.NotFound, ValueError):
        raise HTTPException(404, "Occurrence not found.") from None
    flash(request, "Marked done." if done else "That reminder is no longer due; nothing changed.",
          "ok" if done else "error")
    return back("/")


@app.get("/identity", response_class=HTMLResponse)
def identity(request: Request, owner=Depends(current_owner), session=Depends(db)):
    return page(request, "identity.html", owner=owner, profile=services.active_profile(session, owner),
                history=services.profile_history(session, owner))


@app.post("/identity")
def save_identity(request: Request, name: str = Form(""), locale: str = Form("en"), voice_ref: str = Form(""),
                  tone: str = Form(""), humor: str = Form("0"), curiosity: str = Form("0"), formality: str = Form("0"),
                  verbosity: str = Form("0"), proactivity: str = Form("0"), note: str = Form(""),
                  csrf: str = Form(""), owner=Depends(current_owner), session=Depends(db)):
    # A plain (threadpool) endpoint: the owner row lock in save_profile must never block the event loop.
    check_csrf(request, csrf)
    values = dict(name=name, locale=locale, voice_ref=voice_ref, tone=tone, humor=humor, curiosity=curiosity,
                  formality=formality, verbosity=verbosity, proactivity=proactivity)
    try:
        profile = services.save_profile(session, owner, values, note=note)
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
        raise HTTPException(404, "Version not found.") from None
    flash(request, f"Restored version {version} as version {profile.version}.")
    return back("/identity")


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, owner=Depends(current_owner)):
    return page(request, "settings.html", owner=owner)


@app.post("/settings")
def save_settings(request: Request, timezone: str = Form(""), quiet_start: str = Form(""), quiet_end: str = Form(""),
                  robot_reminder_access: str = Form(""), robot_terms_reviewed: str = Form(""),
                  robot_memory_access: str = Form(""), robot_memory_terms_reviewed: str = Form(""), csrf: str = Form(""),
                  owner=Depends(current_owner), session=Depends(db)):
    check_csrf(request, csrf)
    try:  # validate everything before changing anything
        new_timezone = services.check_timezone(timezone.strip())
        new_start, new_end = dtime.fromisoformat(quiet_start), dtime.fromisoformat(quiet_end)
    except ValueError as error:
        flash(request, f"Settings not saved: {error}", "error")
        return back("/settings")
    access, memory_access = robot_reminder_access == "on", robot_memory_access == "on"
    # Lock and re-read the owner, so a withdrawal saved meanwhile is seen instead of a stale approval.
    services.lock_owner(session, owner)
    session.refresh(owner)
    if request.session.get("epoch") != owner.session_epoch:  # signed out everywhere while this was in flight
        request.session.clear()
        raise LoginRequired()
    granting = (access and not owner.robot_access_approved_at) or (memory_access and not owner.robot_memory_approved_at)
    if granting and time.time() - request.session.get("auth_at", 0) > GRANT_FRESH_SECONDS:
        flash(request, "Settings not saved: sharing data with the vendor needs a recent sign-in. Sign out, sign in "
                       "again and turn it on within 15 minutes.", "error")
        return back("/settings")
    if (access and not owner.robot_access_approved_at and robot_terms_reviewed != "on") or (
            memory_access and not owner.robot_memory_approved_at and robot_memory_terms_reviewed != "on"):
        flash(request, "Settings not saved: confirm that you reviewed the vendor's data terms before turning on "
                       "robot access.", "error")
        return back("/settings")
    changed = access != owner.robot_reminder_access
    memory_changed = memory_access != owner.robot_memory_access
    owner.timezone, owner.quiet_start, owner.quiet_end = new_timezone, new_start, new_end
    owner.robot_reminder_access, owner.robot_memory_access = access, memory_access
    now = utcnow()
    # Each approval is separate; turning access off withdraws it, so turning back on needs a fresh confirmation.
    owner.robot_access_approved_at = (owner.robot_access_approved_at or now) if access else None
    owner.robot_memory_approved_at = (owner.robot_memory_approved_at or now) if memory_access else None
    services.audit(session, actor="owner", action="settings.update", owner_id=owner.id, timezone=new_timezone,
                   quiet_start=new_start.isoformat(), quiet_end=new_end.isoformat(),
                   robot_reminder_access=access, robot_access_changed=changed,
                   robot_memory_access=memory_access, robot_memory_access_changed=memory_changed)
    flash(request, "Settings saved.")
    return back("/settings")


# --- Memory (MEM-01, MEM-02) -----------------------------------------------------

def _memory_page(request, session, owner, editing=None, query=""):
    pending, active = memory.list_memories(session, owner, query)
    return page(request, "memory.html", owner=owner, pending=pending, active=active, editing=editing, query=query,
                ledger_ok=memory.ledger_writable())


@app.get("/memory", response_class=HTMLResponse)
def memory_list(request: Request, q: str = "", owner=Depends(current_owner), session=Depends(db)):
    return _memory_page(request, session, owner, query=q[:100])


@app.post("/memory")
def memory_create(request: Request, text: str = Form(""), private: str = Form(""), csrf: str = Form(""),
                  owner=Depends(current_owner), session=Depends(db)):
    check_csrf(request, csrf)
    try:
        _, created = memory.create_memory(session, owner, text, robot_visible=private != "on")
    except (ValueError, memory.LedgerUnavailable) as error:
        session.rollback()  # a failed change must not be committed by the request
        flash(request, str(error), "error")
        return back("/memory")
    flash(request, "Remembered." if created else "That was already remembered; it's confirmed now.")
    return back("/memory")


@app.get("/memory/{memory_id}", response_class=HTMLResponse)
def memory_edit_form(request: Request, memory_id: str, owner=Depends(current_owner), session=Depends(db)):
    try:
        editing = memory.get_memory(session, owner, memory_id)
    except services.NotFound:
        raise HTTPException(404, "Memory not found.") from None
    return _memory_page(request, session, owner, editing=editing)


@app.post("/memory/{memory_id}")
def memory_edit(request: Request, memory_id: str, text: str = Form(""), private: str = Form(""),
                version: str = Form(""), csrf: str = Form(""), owner=Depends(current_owner), session=Depends(db)):
    check_csrf(request, csrf)
    try:
        memory.update_memory(session, owner, memory_id, text, robot_visible=private != "on",
                             expected_version=int(version) if version.isdigit() else -1)
    except services.NotFound:
        raise HTTPException(404, "Memory not found.") from None
    except (ValueError, memory.LedgerUnavailable) as error:
        session.rollback()  # e.g. the row was flushed but its ledger entry could not be written
        flash(request, str(error), "error")
        return back(f"/memory/{memory_id}")
    flash(request, "Saved.")
    return back("/memory")


@app.post("/memory/{memory_id}/confirm")
def memory_confirm(request: Request, memory_id: str, csrf: str = Form(""), owner=Depends(current_owner),
                   session=Depends(db)):
    check_csrf(request, csrf)
    try:
        memory.confirm_memory(session, owner, memory_id)
    except services.NotFound:
        raise HTTPException(404, "Memory not found.") from None
    flash(request, "Confirmed. The robot can use it now." if owner.robot_memory_access else "Confirmed.")
    return back("/memory")


@app.post("/memory/{memory_id}/delete")
def memory_delete(request: Request, memory_id: str, csrf: str = Form(""), owner=Depends(current_owner),
                  session=Depends(db)):
    check_csrf(request, csrf)
    try:
        memory.delete_memory(session, owner, memory_id)
    except services.NotFound:
        raise HTTPException(404, "Memory not found.") from None
    except memory.LedgerUnavailable as error:
        session.rollback()
        flash(request, str(error), "error")
        return back("/memory")
    flash(request, "Deleted. It stays deleted even if an older backup is restored.")
    return back("/memory")


@app.get("/audit", response_class=HTMLResponse)
def audit_page(request: Request, owner=Depends(current_owner), session=Depends(db)):
    return page(request, "audit.html", owner=owner, events=services.recent_audit(session, owner))


# --- Measurements (R1 gate evidence: NFR-01 to NFR-04) -------------------------------

@app.get("/measurements", response_class=HTMLResponse)
def measurements_page(request: Request, days: int = 30, owner=Depends(current_owner), session=Depends(db)):
    days = days if days in (7, 30) else 30
    now = utcnow()
    return page(request, "measurements.html", owner=owner, days=days, now=now,
                trials=measures.recent_trials(session, owner), m=measures,
                **measures.gates(session, owner, now, days))


@app.post("/measurements/voice")
def voice_trial_add(request: Request, language: str = Form(""), seconds: str = Form(""), no_reply: str = Form(""),
                    reply_ok: str = Form(""), feedback: str = Form(""), note: str = Form(""), csrf: str = Form(""),
                    owner=Depends(current_owner), session=Depends(db)):
    check_csrf(request, csrf)
    try:
        measures.add_trial(session, owner, services.personal_workspace(session, owner).id, language, seconds,
                           reply_ok == "on", note, no_reply=no_reply == "on", feedback=feedback)
    except ValueError as error:
        session.rollback()
        flash(request, str(error), "error")
        return back("/measurements#voice")
    flash(request, "Trial logged.")
    return back("/measurements#voice")


@app.post("/measurements/voice/{trial_id}/delete")
def voice_trial_delete(request: Request, trial_id: str, csrf: str = Form(""), owner=Depends(current_owner),
                       session=Depends(db)):
    check_csrf(request, csrf)
    try:
        found = measures.delete_trial(session, owner, uuid.UUID(trial_id))
    except ValueError:
        found = False
    if not found:
        raise HTTPException(404, "Trial not found.")
    flash(request, "Trial removed.")
    return back("/measurements#voice")


# --- Capabilities and approvals (CAP-01, CAP-02, CAP-03, UI-02) ------------------

def _fresh_auth(request: Request) -> bool:
    return (time.time() - float(request.session.get("auth_at", 0))) <= GRANT_FRESH_SECONDS


def _verify_session_locked(request: Request, session: Session, owner: Owner) -> None:
    """Serialize with sign-out everywhere in strict lock order (owners first) and re-check epoch."""
    services.lock_owner(session, owner)
    session.refresh(owner)
    if request.session.get("epoch") != owner.session_epoch:
        request.session.clear()
        raise LoginRequired()


def _safe_float(raw: str, lo: float, hi: float) -> float | None:
    try:
        val = float(raw.strip())
    except (AttributeError, ValueError):
        return None
    if not (lo <= val <= hi):
        return None
    return round(val, 4)


def _weather_ui_state(grant: capabilities.CapabilityGrant | None, draft: object) -> dict[str, object]:
    spec = capabilities.REGISTRY[capabilities.WEATHER]
    cfg = dict(grant.config) if grant and grant.config else dict(spec.default_config)
    saved_loc = str(cfg.get("location", spec.default_config["location"]))
    saved_lat = cfg.get("latitude", spec.default_config["latitude"])
    saved_lon = cfg.get("longitude", spec.default_config["longitude"])
    matched = weather.match_preset(saved_loc, saved_lat, saved_lon)
    state: dict[str, object] = {
        "enabled": bool(grant and grant.enabled),
        "grant_level": grant.grant_level if grant else spec.min_execute_level,
        "max_calls_per_hour": grant.max_calls_per_hour if grant else spec.default_max_calls_per_hour,
        "providers": list(grant.allowed_providers) if grant else list(spec.default_providers),
        "terms_reviewed": False,
        "selected_location": matched.name if matched else weather.CUSTOM_LOCATION_VALUE,
        "custom_location": "" if matched else saved_loc,
        "latitude": matched.latitude if matched else saved_lat,
        "longitude": matched.longitude if matched else saved_lon,
    }
    if isinstance(draft, dict):
        if "enabled" in draft:
            state["enabled"] = bool(draft["enabled"])
        if draft.get("grant_level") in capabilities.LEVEL_RANK:
            state["grant_level"] = str(draft["grant_level"])
        if isinstance(draft.get("max_calls_per_hour"), int) and 1 <= draft["max_calls_per_hour"] <= 1000:
            state["max_calls_per_hour"] = draft["max_calls_per_hour"]
        if isinstance(draft.get("providers"), list):
            state["providers"] = [p for p in draft["providers"] if p in spec.available_providers]
        if "terms_reviewed" in draft:
            state["terms_reviewed"] = bool(draft["terms_reviewed"])
        draft_loc = str(draft.get("location", ""))
        preset = weather.PRESET_BY_NAME.get(draft_loc)
        if preset is not None:
            state["selected_location"] = preset.name
            state["custom_location"] = ""
            state["latitude"] = preset.latitude
            state["longitude"] = preset.longitude
        elif draft_loc == weather.CUSTOM_LOCATION_VALUE:
            state["selected_location"] = weather.CUSTOM_LOCATION_VALUE
            state["custom_location"] = str(draft.get("custom_location", state["custom_location"]))[:80]
            if isinstance(draft.get("latitude"), (int, float)):
                state["latitude"] = draft["latitude"]
            if isinstance(draft.get("longitude"), (int, float)):
                state["longitude"] = draft["longitude"]
    return state


@app.get("/capabilities", response_class=HTMLResponse)
def capabilities_page(request: Request, owner=Depends(current_owner), session=Depends(db)):
    workspace = services.personal_workspace(session, owner)
    grants = capabilities.list_grants(session, owner, workspace)
    specs = list(capabilities.REGISTRY.values())
    approvals = capabilities.list_approvals(session, owner, workspace)
    executions = capabilities.recent_executions(session, owner, workspace)
    weather_draft = request.session.pop("weather_draft", None)
    weather_ui = _weather_ui_state(grants.get(capabilities.WEATHER), weather_draft)
    return page(
        request, "capabilities.html", owner=owner, workspace=workspace, specs=specs, grants=grants,
        approvals=approvals, executions=executions, levels=capabilities.GRANT_LEVELS,
        level_labels=capabilities.LEVEL_LABELS, level_rank=capabilities.LEVEL_RANK,
        weather_ui=weather_ui, weather_preset_groups=weather.PRESET_GROUPS,
        weather_custom_value=weather.CUSTOM_LOCATION_VALUE,
        jina_configured=search.is_valid_api_key(settings().jina_api_key),
        searxng_configured=search.is_valid_searxng_url(settings().searxng_url),
    )


@app.post("/capabilities/{capability}/grant")
def capability_grant_save(
    request: Request, capability: str, enabled: str = Form(""), grant_level: str = Form("L0"),
    providers: list[str] = Form([]), max_calls_per_hour: str = Form(""), location: str = Form(""),
    custom_location: str = Form(""), latitude: str = Form(""), longitude: str = Form(""),
    max_results: str = Form(""), terms_reviewed: str = Form(""), action: str = Form("save"), csrf: str = Form(""),
    owner=Depends(current_owner), session=Depends(db),
):
    check_csrf(request, csrf)
    spec = capabilities.get_spec(capability)
    if spec is None:
        raise HTTPException(404, "Capability not found.")
    workspace = services.personal_workspace(session, owner)
    _verify_session_locked(request, session, owner)
    if action == "fill" and capability == capabilities.WEATHER:
        loc = location.strip()
        preset = weather.PRESET_BY_NAME.get(loc)
        draft: dict[str, object] = {
            "enabled": enabled == "on",
            "grant_level": grant_level.strip() if grant_level.strip() in capabilities.LEVEL_RANK else spec.min_execute_level,
            "providers": [p for p in providers if p in spec.available_providers],
            "terms_reviewed": terms_reviewed == "on",
        }
        try:
            parsed_limit = int(max_calls_per_hour.strip())
            if 1 <= parsed_limit <= 1000:
                draft["max_calls_per_hour"] = parsed_limit
        except ValueError:
            pass
        if preset is not None:
            draft["location"] = preset.name
            flash(request, f"Filled coordinates for {preset.name} ({preset.latitude}, {preset.longitude}). "
                           "Click Save grant to apply.")
        else:
            draft["location"] = weather.CUSTOM_LOCATION_VALUE
            draft["custom_location"] = custom_location.strip()[:80]
            lat_val = _safe_float(latitude, -90.0, 90.0)
            lon_val = _safe_float(longitude, -180.0, 180.0)
            if lat_val is not None:
                draft["latitude"] = lat_val
            if lon_val is not None:
                draft["longitude"] = lon_val
            flash(request, "Enter your custom location name and coordinates, then click Save grant.")
        request.session["weather_draft"] = draft
        return back("/capabilities#cap-weather-forecast")

    request.session.pop("weather_draft", None)
    is_enabled = enabled == "on"
    config: dict[str, object] = {}
    if capability == capabilities.WEATHER:
        config = weather.resolve_location_config(location, custom_location, latitude, longitude)
    elif capability == capabilities.WEB_SEARCH:
        config = {"max_results": max_results.strip() or spec.default_config["max_results"]}
    try:
        max_calls = int(max_calls_per_hour.strip() or spec.default_max_calls_per_hour) if is_enabled else None
        capabilities.save_grant(
            session, owner, workspace, capability,
            enabled=is_enabled, grant_level=grant_level.strip(), allowed_providers=providers,
            config=config, max_calls_per_hour=max_calls,
            terms_reviewed=terms_reviewed == "on",
            fresh_auth=_fresh_auth(request),
        )
    except (ValueError, capabilities.PolicyError) as error:
        session.rollback()
        flash(request, f"Capability not saved: {error}", "error")
        return back("/capabilities")
    flash(request, f"Saved grant for {spec.title}.")
    return back("/capabilities")


@app.post("/capabilities/weather.forecast/test")
def capability_weather_test(request: Request, csrf: str = Form(""), owner=Depends(current_owner), session=Depends(db)):
    check_csrf(request, csrf)
    owner_id = owner.id
    workspace_id = services.personal_workspace(session, owner).id
    expected_epoch = int(request.session.get("epoch", -1))
    # End the route's read transaction before run_weather opens its own short reserve/finish transactions.
    session.commit()
    result = capabilities.run_weather(
        owner_id, workspace_id, {"days": 1}, actor="owner",
        pre_admit=lambda s, o: _verify_session_locked(request, s, o),
        expected_session_epoch=expected_epoch,
    )
    if result.outcome == "ok":
        cur = result.data["current"]
        flash(request, f"Weather ({result.provider}): {result.data['location']} — {cur['condition']}, "
                       f"{cur['temperature_c']}°C.")
    else:
        flash(request, f"Weather check {result.outcome}: {result.reason.replace('_', ' ')}.", "error")
    return back("/capabilities")


@app.post("/capabilities/web.search/test")
def capability_search_test(
    request: Request, query: str = Form(""), csrf: str = Form(""),
    owner=Depends(current_owner), session=Depends(db),
):
    check_csrf(request, csrf)
    owner_id = owner.id
    workspace_id = services.personal_workspace(session, owner).id
    expected_epoch = int(request.session.get("epoch", -1))
    session.commit()
    result = capabilities.run_search(
        owner_id, workspace_id, {"query": query}, actor="owner",
        pre_admit=lambda s, o: _verify_session_locked(request, s, o),
        expected_session_epoch=expected_epoch,
    )
    if result.outcome == "ok":
        items = result.data.get("results") or []
        if items:
            top = items[0]
            title_short = str(top["title"])[:60] + ("…" if len(str(top["title"])) > 60 else "")
            url_short = str(top["url"])[:90] + ("…" if len(str(top["url"])) > 90 else "")
            msg = f"Search ({result.provider}): {len(items)} result(s) — Top: {title_short} ({url_short})"
            # Keep the signed session cookie well under the 4 KiB browser limit even for multi-byte UTF-8.
            while len(msg.encode("utf-8")) > 280:
                msg = msg[:-2] + "…"
            flash(request, msg)
        else:
            flash(request, f"Search ({result.provider}): no results found.")
    else:
        flash(request, f"Search check {result.outcome}: {result.reason.replace('_', ' ')}.", "error")
    return back("/capabilities#cap-web-search")


@app.post("/capabilities/reminders.create/request")
def capability_reminder_request(
    request: Request, title: str = Form(""), due_local: str = Form(""), recurrence: str = Form("none"),
    notes: str = Form(""), csrf: str = Form(""), owner=Depends(current_owner), session=Depends(db),
):
    check_csrf(request, csrf)
    workspace = services.personal_workspace(session, owner)
    _verify_session_locked(request, session, owner)
    try:
        due_utc = services.parse_local(due_local.strip(), owner.timezone)
    except ValueError as error:
        flash(request, f"Reminder request rejected: {error}", "error")
        return back("/capabilities#cap-reminders-create")
    due_iso = due_utc.isoformat(timespec="seconds").replace("+00:00", "Z")
    result = capabilities.execute(
        session, owner, workspace, capabilities.REMINDER_CREATE,
        {"title": title, "due_at": due_iso, "recurrence": recurrence, "notes": notes},
        actor="owner",
    )
    if result.outcome == "ok":
        flash(request, f"Reminder created under preauthorized grant: {result.data['title']}.")
    elif result.outcome == "approval_required":
        flash(request, "Created a bound approval request below. Review and approve it before execution.")
        return back("/capabilities#approvals")
    else:
        flash(request, f"Reminder request {result.outcome}: {result.reason.replace('_', ' ')}.", "error")
    return back("/capabilities#cap-reminders-create")


@app.post("/capabilities/approvals/{approval_id}/decide")
def capability_approval_decide(request: Request, approval_id: str, decision: str = Form(""), csrf: str = Form(""),
                               owner=Depends(current_owner), session=Depends(db)):
    check_csrf(request, csrf)
    if decision not in ("approve", "deny"):
        flash(request, "Unknown approval decision.", "error")
        return back("/capabilities#approvals")
    try:
        aid = uuid.UUID(approval_id)
    except ValueError:
        raise HTTPException(404, "Approval request not found.") from None
    workspace = services.personal_workspace(session, owner)
    _verify_session_locked(request, session, owner)
    try:
        approval = capabilities.decide_approval(
            session, owner, workspace, aid, approve=decision == "approve", fresh_auth=_fresh_auth(request),
        )
    except services.NotFound:
        raise HTTPException(404, "Approval request not found.") from None
    except capabilities.PolicyError as error:
        flash(request, str(error), "error")
        return back("/capabilities#approvals")
    flash(request, f"Approval {approval.status}.")
    return back("/capabilities#approvals")


@app.post("/capabilities/approvals/{approval_id}/execute")
def capability_approval_execute(request: Request, approval_id: str, csrf: str = Form(""),
                                owner=Depends(current_owner), session=Depends(db)):
    check_csrf(request, csrf)
    try:
        aid = uuid.UUID(approval_id)
    except ValueError:
        raise HTTPException(404, "Approval request not found.") from None
    workspace = services.personal_workspace(session, owner)
    _verify_session_locked(request, session, owner)
    from ..models import CapabilityApproval

    approval = session.scalar(select(CapabilityApproval).where(
        CapabilityApproval.id == aid, CapabilityApproval.owner_id == owner.id,
        CapabilityApproval.workspace_id == workspace.id,
    ))
    if approval is None:
        raise HTTPException(404, "Approval request not found.")
    if approval.status != "approved":
        flash(request, f"Approval cannot be executed because it is {approval.status}.", "error")
        return back("/capabilities#approvals")
    result = capabilities.execute(
        session, owner, workspace, approval.capability, dict(approval.arguments),
        actor="owner", approval_id=approval.id, approval_nonce=approval.nonce,
    )
    if result.outcome == "ok":
        flash(request, f"Executed {approval.capability} using single-use approval.")
    else:
        flash(request, f"Execution {result.outcome}: {result.reason.replace('_', ' ')}.", "error")
    return back("/capabilities#approvals")
