"""Outbound bridge between the XiaoZhi MCP access point and Sanding's stdio tool server.

Behaves like the upstream XiaoZhi example bridge: one outbound WSS session,
one child process, line-delimited JSON-RPC in both directions, reconnect with
backoff. Written for Sanding so that the endpoint never reaches a log and the
connection state is visible in the console.

Run: MCP_ENDPOINT=wss://... python -m sanding.mcp_connector
"""

import asyncio
import contextlib
import logging
import os
import random
import signal
import sys
from urllib.parse import urlsplit

import websockets
from sqlalchemy.dialects.postgresql import insert

from .db import session_scope
from .models import Heartbeat
from .scheduling import utcnow

log = logging.getLogger("sanding.mcp_connector")
MAX_LINE = 1024 * 1024
MAX_BACKOFF = 300


class Redactor(logging.Filter):
    def __init__(self, secret: str):
        super().__init__()
        self.secret = secret

    def filter(self, record):
        message = record.getMessage()
        if self.secret and self.secret in message:
            record.msg, record.args = message.replace(self.secret, "<MCP_ENDPOINT>"), ()
        return True


def report(connected: bool, **info) -> None:
    """Record connector state for the console. Failures here never stop the bridge."""
    try:
        now = utcnow()
        payload = {"connected": connected, **info}
        with session_scope() as session:
            session.execute(insert(Heartbeat).values(name="mcp_connector", beat_at=now, info=payload)
                            .on_conflict_do_update(index_elements=["name"], set_={"beat_at": now, "info": payload}))
    except Exception:
        log.warning("could not record connector state", exc_info=False)


async def pump_ws_to_child(ws, child):
    async for message in ws:
        if isinstance(message, bytes):
            message = message.decode("utf-8")
        child.stdin.write(message.rstrip("\n").encode() + b"\n")
        await child.stdin.drain()


async def pump_child_to_ws(child, ws):
    while line := await child.stdout.readline():
        await ws.send(line.decode("utf-8").rstrip("\n"))


async def pump_stderr(child):
    while line := await child.stderr.readline():
        sys.stderr.write(line.decode("utf-8", "replace"))
        sys.stderr.flush()


async def session(endpoint: str, command: list[str]) -> None:
    async with websockets.connect(endpoint, ping_interval=20, ping_timeout=20, max_size=MAX_LINE,
                                  open_timeout=15) as ws:
        log.info("connected to access point %s", urlsplit(endpoint).hostname)
        child = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.PIPE,
                                                     stdout=asyncio.subprocess.PIPE,
                                                     stderr=asyncio.subprocess.PIPE, limit=MAX_LINE)
        report(True, since=utcnow().isoformat(timespec="seconds"))
        tasks = [asyncio.create_task(pump_ws_to_child(ws, child)), asyncio.create_task(pump_child_to_ws(child, ws)),
                 asyncio.create_task(pump_stderr(child))]
        try:
            done, _ = await asyncio.wait(tasks[:2], return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if task.exception():
                    raise task.exception()
        finally:
            for task in tasks:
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
        try:
            await session(endpoint, command)
            log.warning("access point session ended")
            backoff = 1
        except Exception as error:
            log.warning("access point session failed: %s: %s", type(error).__name__, error)
        report(False, since=utcnow().isoformat(timespec="seconds"))
        delay = backoff + random.uniform(0, backoff / 2)
        log.info("reconnecting in %.0fs", delay)
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), delay)
        backoff = min(backoff * 2, MAX_BACKOFF)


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
