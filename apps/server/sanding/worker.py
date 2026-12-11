"""Background worker: the VPS is the sole reminder scheduler (PRO-01, OPS-01).

Records each due occurrence once, without inference, and expires stale ones.
Run: python -m sanding.worker
"""

import logging
import signal
import socket
import threading

from sqlalchemy.dialects.postgresql import insert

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


def tick() -> tuple[int, int]:
    with session_scope() as session:
        recorded = record_due(session)
        expired = expire_stale(session)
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
