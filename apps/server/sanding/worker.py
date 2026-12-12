"""Background worker: the VPS is the sole reminder scheduler (PRO-01, OPS-01).

Records each due occurrence once, without inference, and expires stale ones.
Run: python -m sanding.worker
"""

import logging
import os
import signal
import socket
import threading
import urllib.request

from sqlalchemy.dialects.postgresql import insert

from . import capabilities, logsafe, measures, memory
from .config import settings
from .db import session_scope
from .models import Heartbeat
from .scheduling import expire_stale, record_due, utcnow

log = logging.getLogger("sanding.worker")
stop = threading.Event()


def beat(session, name: str, **info) -> None:
    now = utcnow()
    session.execute(insert(Heartbeat).values(name=name, beat_at=now, info=info)
                    .on_conflict_do_update(index_elements=["name"], set_={"beat_at": now, "info": info}))


PROBE_INTERVAL = 20  # seconds between API probes (NFR-03); at least two per minute


def probe_api(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=5) as response:  # noqa: S310 (fixed internal URL from config)
            return bool(response.status == 200)
    except Exception:
        return False


def probe_loop(url: str) -> None:
    """Probe the API in its own thread, one probe at a time, so a slow or hanging API never delays
    reminder scheduling. Each result is recorded in the minute the probe started; a probe that
    never returns leaves later minutes unchecked, which count as down."""
    while not stop.is_set():
        started = utcnow()
        ok = probe_api(url)
        try:
            with session_scope() as session:
                measures.mark_api(session, started, ok)
        except Exception:
            log.exception("could not record the API probe")
        stop.wait(PROBE_INTERVAL)


def tick() -> tuple[int, int]:
    with session_scope() as session:
        recorded = record_due(session)
        expired = expire_stale(session)
        beat(session, "worker", host=socket.gethostname(), recorded=recorded, expired=expired)
    # Robot suggestions, one per transaction (memory.file_next_suggestion).
    try:
        for _ in range(50):
            with session_scope() as session:
                if not memory.file_next_suggestion(session):
                    break
    except Exception:
        log.exception("could not file robot suggestions")
    # Reconcile orphaned in-flight capability reservations after their deadline passes.
    try:
        with session_scope() as session:
            capabilities.sweep_stale_executions(session)
    except Exception:
        log.exception("could not sweep stale capability executions")
    # Runtime evidence in its own transaction: a measurement problem never rolls back scheduling.
    try:
        with session_scope() as session:
            now = utcnow()
            measures.mark_scheduler(session, now)
            if now.minute == 0:  # a few cheap indexed deletes an hour
                measures.prune_minutes(session, now)
    except Exception:
        log.exception("could not record the uptime sample")
    return recorded, expired


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logsafe.install()  # exception text can quote personal data
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    interval = settings().worker_interval
    log.info("worker started, interval %.0fs", interval)
    url = os.getenv("SANDING_API_PROBE_URL", "")
    if url:
        threading.Thread(target=probe_loop, args=(url,), name="api-probe", daemon=True).start()
    else:
        log.warning("SANDING_API_PROBE_URL is not set: availability minutes will read 'API not checked'")
    failures = 0
    while not stop.is_set():
        try:
            recorded, expired = tick()
            failures = 0
            if recorded or expired:
                log.info("recorded %d occurrence(s), expired %d", recorded, expired)
        except Exception:  # keep the scheduler alive; bounded backoff on repeated failures
            failures += 1
            log.exception("tick failed (%d in a row)", failures)
        stop.wait(min(interval * (2 ** min(failures, 4)), 300) if failures else interval)
    log.info("worker stopped")


if __name__ == "__main__":
    main()
