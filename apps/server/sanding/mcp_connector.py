"""Outbound bridge between the XiaoZhi MCP access point and Sanding's stdio tool server.

Behaves like the upstream XiaoZhi example bridge: one outbound WSS session,
one child process, line-delimited JSON-RPC in both directions, reconnect with
backoff. Written for Sanding so that the endpoint never reaches a log and the
connection state is visible in the console.

Run: MCP_ENDPOINT=wss://... python -m sanding.mcp_connector
"""

import asyncio
import contextlib
import json
import logging
import os
import random
import re
import signal
import sys
import threading
import time
from urllib.parse import parse_qsl, urlsplit

import websockets
from sqlalchemy.dialects.postgresql import insert

from .db import session_scope
from .models import Heartbeat
from .scheduling import utcnow

log = logging.getLogger("sanding.mcp_connector")
MAX_LINE = 1024 * 1024
MAX_BACKOFF = 300
HEALTHY_SESSION_SECONDS = 300  # a session this long resets the reconnect backoff
HEARTBEAT_SECONDS = 60
child_log = logging.getLogger("sanding.mcp_tools.stderr")


class Redactor(logging.Filter):
    """Removes the access-point URL, its query string and each credential value from log records.

    Runs on the full message; truncation happens afterwards, so a secret can never be cut in half
    and leave a prefix behind.
    """

    MAX_MESSAGE = 4000

    def __init__(self, secret: str):
        super().__init__()
        parts = urlsplit(secret) if secret else None
        candidates = [secret]
        if parts and parts.query:
            candidates.append(parts.query)
            # each value both as sent (percent-encoded) and decoded
            raw = [pair.partition("=")[2] for pair in parts.query.split("&")]
            decoded = [value for _, value in parse_qsl(parts.query, keep_blank_values=True)]
            candidates += [value for value in (*raw, *decoded) if value]
        # longest first, so a full URL is replaced before its pieces
        values = sorted(set(candidates), key=len, reverse=True)
        self.secrets = [v for v in values if len(v) >= 8]
        # Short values are redacted wherever they stand alone, without mangling longer words.
        self.short = [re.compile(rf"(?<![A-Za-z0-9]){re.escape(v)}(?![A-Za-z0-9])") for v in values if len(v) < 8]

    def redact(self, message: str) -> str:
        for value in self.secrets:
            message = message.replace(value, "<redacted>")
        for pattern in self.short:
            message = pattern.sub("<redacted>", message)
        return message

    def filter(self, record):
        message = record.getMessage()
        if record.exc_info:  # tracebacks can quote the URL too; keep only the exception type
            message += f" ({record.exc_info[0].__name__})"
            record.exc_info = record.exc_text = None
        message = self.redact(message)
        if len(message) > self.MAX_MESSAGE:
            message = message[: self.MAX_MESSAGE] + " [truncated]"
        record.msg, record.args = message, ()
        return True


_state_lock = threading.Lock()
_generation = 0  # bumped on every disconnect; a heartbeat from an older session is dropped


def report(connected: bool, generation: int | None = None, **info) -> None:
    """Record connector state for the console. Failures here never stop the bridge.

    A 'connected' heartbeat carries the session generation; if that session has since ended,
    the write is skipped, so it can never overwrite the disconnected state.
    """
    global _generation
    try:
        with _state_lock:
            if connected and generation is not None and generation != _generation:
                return
            if not connected:
                _generation += 1
            now = utcnow()
            payload = {"connected": connected, **info}
            with session_scope() as session:
                session.execute(insert(Heartbeat).values(name="mcp_connector", beat_at=now, info=payload)
                                .on_conflict_do_update(index_elements=["name"], set_={"beat_at": now, "info": payload}))
    except Exception:
        log.warning("could not record connector state", exc_info=False)


def one_line(message: str | bytes) -> bytes | None:
    """A frame becomes exactly one stdio record: one parsed JSON-RPC object (or batch) re-serialized
    on one line. Anything else is dropped, so embedded newlines cannot split or inject records."""
    try:
        value = json.loads(message)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(value, dict | list):
        return None
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"


async def pump_ws_to_child(ws, child):
    async for message in ws:
        record = one_line(message)
        if record is None:
            log.warning("dropped a malformed frame from the access point")  # never its content
            continue
        child.stdin.write(record)
        await child.stdin.drain()


async def pump_child_to_ws(child, ws):
    while line := await child.stdout.readline():
        await ws.send(line.decode("utf-8").rstrip("\n"))


async def pump_stderr(child):
    # Through logging, so the redaction filter applies to everything the tool server prints.
    while line := await child.stderr.readline():
        child_log.info("%s", line.decode("utf-8", "replace").rstrip())  # redacted, then truncated, by the filter


async def keep_reporting(since: str, generation: int):
    while True:
        await asyncio.sleep(HEARTBEAT_SECONDS)
        await asyncio.to_thread(report, True, generation, since=since)


async def session(endpoint: str, command: list[str], stop: asyncio.Event) -> None:
    async with websockets.connect(endpoint, ping_interval=20, ping_timeout=20, max_size=MAX_LINE,
                                  open_timeout=15) as ws:
        log.info("connected to access point %s", urlsplit(endpoint).hostname)
        child = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.PIPE,
                                                     stdout=asyncio.subprocess.PIPE,
                                                     stderr=asyncio.subprocess.PIPE, limit=MAX_LINE)
        since = utcnow().isoformat(timespec="seconds")
        generation = _generation
        await asyncio.to_thread(report, True, generation, since=since)
        pumps = [asyncio.create_task(pump_ws_to_child(ws, child)), asyncio.create_task(pump_child_to_ws(child, ws))]
        helpers = [asyncio.create_task(pump_stderr(child)), asyncio.create_task(keep_reporting(since, generation))]
        stopper = asyncio.create_task(stop.wait())
        try:
            done, _ = await asyncio.wait([*pumps, stopper], return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                error = None if task is stopper or task.cancelled() else task.exception()
                if error is not None:
                    raise error
        finally:
            for task in (*pumps, *helpers, stopper):
                task.cancel()
            if child.returncode is None:
                child.terminate()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(child.wait(), 5)
                if child.returncode is None:
                    child.kill()


async def run(endpoint: str, command: list[str], stop: asyncio.Event) -> None:
    backoff = 1
    while not stop.is_set():
        started = time.monotonic()
        try:
            await session(endpoint, command, stop)
            if not stop.is_set():
                log.warning("access point session ended")
            # Reset only after a sustained session: repeated short sessions must not respawn at once.
            if time.monotonic() - started >= HEALTHY_SESSION_SECONDS:
                backoff = 1
        except Exception as error:
            # Never log the error text: it can quote the URL or a vendor-supplied close reason.
            code = getattr(getattr(error, "rcvd", None), "code", None)
            log.warning("access point session failed: %s%s", type(error).__name__,
                        f" (close code {code})" if code is not None else "")
        await asyncio.to_thread(report, False, since=utcnow().isoformat(timespec="seconds"))
        if stop.is_set():
            break
        delay = backoff + random.uniform(0, backoff / 2)
        log.info("reconnecting in %.0fs", delay)
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), delay)
        backoff = min(backoff * 2, MAX_BACKOFF)
    log.info("connector stopped")


def main() -> None:
    endpoint = os.environ.get("MCP_ENDPOINT", "")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for handler in logging.getLogger().handlers:
        handler.addFilter(Redactor(endpoint))
    if not endpoint.startswith("wss://"):
        sys.exit("MCP_ENDPOINT must be set to the wss:// access point address.")
    child_env_command = [sys.executable, "-m", "sanding.mcp_tools"]
    # The tool server never needs the endpoint.
    os.environ.pop("MCP_ENDPOINT", None)

    async def entry():
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        await run(endpoint, child_env_command, stop)

    asyncio.run(entry())


if __name__ == "__main__":
    main()
