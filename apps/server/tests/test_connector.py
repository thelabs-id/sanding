import asyncio
import logging
import sys

import websockets

from sanding import mcp_connector

ENDPOINT_SECRET = "token=abc"
ECHO = [sys.executable, "-c",
        "import sys\nfor line in sys.stdin:\n    print(line, end='', flush=True)\n"
        "    print('child saw ws://x/?token=abc', file=sys.stderr, flush=True)"]


def test_connector_relays_redacts_and_stops(caplog):
    async def scenario(endpoint_holder):
        received = asyncio.Queue()

        async def handler(ws):
            await ws.send('{"jsonrpc":"2.0","id":1}')
            await received.put(await ws.recv())
            await ws.wait_closed()

        async with websockets.serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            endpoint = f"ws://127.0.0.1:{port}/?{ENDPOINT_SECRET}"
            endpoint_holder.append(endpoint)
            stop = asyncio.Event()
            task = asyncio.create_task(mcp_connector.run(endpoint, ECHO, stop))
            assert await asyncio.wait_for(received.get(), 10) == '{"jsonrpc":"2.0","id":1}'
            await asyncio.sleep(0.5)
            stop.set()
            await asyncio.wait_for(task, 5)  # a healthy session must end promptly on SIGTERM

    holder: list[str] = []
    redactor = mcp_connector.Redactor(f"ws://127.0.0.1/?{ENDPOINT_SECRET}")
    caplog.handler.addFilter(redactor)
    with caplog.at_level(logging.INFO):
        asyncio.run(scenario(holder))
    assert "child saw" in caplog.text            # tool-server stderr goes through logging
    assert ENDPOINT_SECRET not in caplog.text     # and the token is redacted there
    assert "connector stopped" in caplog.text


def test_redaction_covers_isolated_values_and_runs_before_truncation():
    import logging as _l
    redactor = mcp_connector.Redactor("wss://api.example/mcp/?token=abcdef123456&x=1")
    long = "x" * 3995 + "abcdef123456"
    for message in ("value abcdef123456 alone", long):
        record = _l.LogRecord("t", _l.INFO, __file__, 1, "%s", (message,), None)
        redactor.filter(record)
        assert "abcdef" not in record.getMessage()


def test_late_heartbeat_cannot_overwrite_disconnected(monkeypatch):
    writes = []

    class Scope:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, statement):
            writes.append(statement.compile().params["info"]["connected"])

    monkeypatch.setattr(mcp_connector, "session_scope", Scope)
    generation = mcp_connector._generation
    mcp_connector.report(False)            # session ended
    mcp_connector.report(True, generation)  # heartbeat that was already in flight
    assert writes == [False]


def test_redaction_covers_percent_encoded_values():
    import logging as _l
    redactor = mcp_connector.Redactor("wss://api.example/mcp/?token=ab%2Bcd%2Fef12&agent=x1y2")
    for message in ("raw ab%2Bcd%2Fef12 here", "decoded ab+cd/ef12 here", "short x1y2"):
        record = _l.LogRecord("t", _l.INFO, __file__, 1, "%s", (message,), None)
        redactor.filter(record)
        text = record.getMessage()
        assert "ab%2B" not in text and "ab+cd" not in text and "x1y2" not in text


def test_redaction_covers_very_short_values_without_mangling_words():
    import logging as _l
    redactor = mcp_connector.Redactor("wss://api.example/mcp/?k=Q7z&token=abcdefgh1234")
    record = _l.LogRecord("t", _l.INFO, __file__, 1, "%s", ("value Q7z; QQ7zz stays", ), None)
    redactor.filter(record)
    assert record.getMessage() == "value <redacted>; QQ7zz stays"
