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

from . import measures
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


def probe_api() -> bool | None:
    """NFR-03: is the API answering? None when no probe URL is configured (e.g. in tests)."""
    url = os.getenv("SANDING_API_PROBE_URL", "")
    if not url:
        return None
    try:
        with urllib.request.urlopen(url, timeout=5) as response:  # noqa: S310 (fixed internal URL from config)
            return response.status == 200
    except Exception:
        return False


def tick() -> tuple[int, int]:
    api_ok = probe_api()  # outside the transaction: no row lock is held while waiting on the network
    with session_scope() as session:
        recorded = record_due(session)
        expired = expire_stale(session)
        now = utcnow()
        measures.record_minute(session, now, api_ok)
        if now.minute == 0:  # a few cheap indexed deletes an hour
            measures.prune_minutes(session, now)
        beat(session, "worker", host=socket.gethostname(), recorded=recorded, expired=expired)
    return recorded, expired


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    interval = settings().worker_interval
    log.info("worker started, interval %.0fs", interval)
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
