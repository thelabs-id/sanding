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
