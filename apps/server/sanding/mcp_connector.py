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
from collections import deque
from urllib.parse import parse_qsl, urlsplit

import websockets
from sqlalchemy.dialects.postgresql import insert

from .config import settings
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


def parse_frame(message: str | bytes) -> dict | list | None:
    """One frame, one JSON-RPC message (an object, or a batch of objects); None for anything else."""
    try:
        value = json.loads(message)
    except (ValueError, UnicodeError, RecursionError):
        return None
    if isinstance(value, dict) or (isinstance(value, list) and value and all(isinstance(v, dict) for v in value)):
        return value
    return None


def one_line(value: dict | list) -> bytes | None:
    """Re-serialized on exactly one line, so embedded newlines cannot split or inject stdio records.
    None when it cannot be represented faithfully (a number beyond float range, a lone surrogate)."""
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode() + b"\n"
    except (ValueError, UnicodeError, RecursionError):
        return None


class CallBudget:
    """Tool calls the vendor's agent may make, admitted in the connector before they reach the tool
    process, so the allowance survives reconnects (it resets only when the connector restarts).
    Refused calls never reach the database; one aggregate audit row a minute records how many."""

    def __init__(self, per_minute: int = 20, per_day: int = 400, clock=time.monotonic):
        self.per_minute, self.per_day, self.clock = per_minute, per_day, clock
        self.calls: deque[float] = deque()
        self.dropped, self.reported_at = 0, None

    def take(self, count: int = 1) -> bool:
        """Admit all `count` calls, or none of them."""
        now = self.clock()
        while self.calls and now - self.calls[0] >= 86400:
            self.calls.popleft()
        last_minute = 0
        for t in reversed(self.calls):  # newest first: stops at the first call older than a minute
            if now - t >= 60:
                break
            last_minute += 1
        if last_minute + count > self.per_minute or len(self.calls) + count > self.per_day:
            self.dropped += count
            return False
        self.calls.extend([now] * count)
        return True

    def report_due(self) -> int:
        """Dropped calls to report now (at most once a minute), or 0."""
        now = self.clock()
        if self.dropped and (self.reported_at is None or now - self.reported_at >= 60):
            count, self.dropped, self.reported_at = self.dropped, 0, now
            return count
        return 0


BUDGET = CallBudget()  # one for the connector's lifetime: reconnecting does not refill it
OVER_BUDGET = "Too many requests to Sanding right now. Try again later."


def refusals(value: dict | list) -> list[dict]:
    """Responses for a message refused by the budget: a tool error for each call, an error otherwise."""
    replies = []
    for item in value if isinstance(value, list) else [value]:
        if "id" not in item:  # a notification gets no response
            continue
        if item.get("method") == "tools/call":
            replies.append({"jsonrpc": "2.0", "id": item["id"],
                            "result": {"content": [{"type": "text", "text": OVER_BUDGET}], "isError": True}})
        else:
            replies.append({"jsonrpc": "2.0", "id": item["id"], "error": {"code": -32000, "message": OVER_BUDGET}})
    return replies


async def report_refused(budget: CallBudget) -> None:
    dropped = budget.report_due()
    if not dropped:
        return
    log.warning("refused %d robot tool calls over the call budget", dropped)
    try:
        from .mcp_tools import audit_call

        await asyncio.to_thread(audit_call, settings().mcp_owner, "rejected", "over_budget", {"dropped_calls": dropped})
    except Exception:
        log.warning("could not record refused tool calls", exc_info=False)


async def pump_ws_to_child(ws, child, budget: CallBudget = BUDGET):
    async for message in ws:
        value = parse_frame(message)
        record = one_line(value) if value is not None else None
        if value is None or record is None:
            log.warning("dropped a malformed frame from the access point")  # never its content
            continue
        items = value if isinstance(value, list) else [value]
        calls = sum(1 for item in items if item.get("method") == "tools/call")
        if calls and not budget.take(calls):
            replies = refusals(value)
            if replies:
                await ws.send(json.dumps(replies if isinstance(value, list) else replies[0]))
            await report_refused(budget)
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
        except Exception as error:
            # Never log the error text: it can quote the URL or a vendor-supplied close reason.
            code = getattr(getattr(error, "rcvd", None), "code", None)
            log.warning("access point session failed: %s%s", type(error).__name__,
                        f" (close code {code})" if code is not None else "")
        # Reset only after a sustained session, however it ended: short sessions must not respawn at once.
        if time.monotonic() - started >= HEALTHY_SESSION_SECONDS:
            backoff = 1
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
