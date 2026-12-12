"""End-to-end check of the real robot tools server over stdio.

The connector relays the vendor's JSON-RPC lines to `python -m sanding.mcp_tools`
unchanged, so this test speaks raw JSON-RPC the same way instead of using the MCP
client library: a library upgrade that breaks the server (or the wire format the
vendor sees) fails here even when the unit tests, which call the tools directly,
still pass.
"""

import json
import os
import subprocess
import sys

from sqlalchemy import select

from sanding import dbroles, memory
from sanding.db import session_scope
from sanding.models import AuditEvent, Memory

from .conftest import make_owner

TIMEOUT = 60


class StdioServer:
    """The real tool process, connected as the robot tools' database role, as in production."""

    def __init__(self):
        self.proc = subprocess.Popen([sys.executable, "-m", "sanding.mcp_tools"], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                     env=dict(os.environ, PGOPTIONS=f"-c role={dbroles.TOOLS}"))
        self.next_id = 0

    def send(self, message):
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def request(self, method, params=None):
        self.next_id += 1
        self.send({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params or {}})
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise AssertionError("server exited: " + self.proc.stderr.read()[-2000:])
            reply = json.loads(line)
            if reply.get("id") == self.next_id:
                return reply

    def call(self, name, arguments):
        result = self.request("tools/call", {"name": name, "arguments": arguments})["result"]
        return result.get("isError", False), result["content"][0]["text"]

    def close(self):
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def test_tools_server_answers_over_stdio(session):
    make_owner(session, memory_access=True)
    server = StdioServer()
    try:
        init = server.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                             "clientInfo": {"name": "sanding-test", "version": "0"}})
        assert init["result"]["serverInfo"]["name"] == "Sanding"
        server.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        tools = {t["name"]: t for t in server.request("tools/list")["result"]["tools"]}
        assert set(tools) == {"sanding_reminders", "sanding_preferences", "sanding_remember",
                              "sanding_weather", "sanding_search"}
        assert tools["sanding_remember"]["inputSchema"]["required"] == ["preference"]
        assert "topic" in tools["sanding_preferences"]["inputSchema"]["properties"]
        assert "days" in tools["sanding_weather"]["inputSchema"]["properties"]
        assert tools["sanding_search"]["inputSchema"]["required"] == ["query"]

        error, text = server.call("sanding_remember", {"preference": "I like kopi tubruk"})
        assert not error and json.loads(text)["saved"] is True

        error, text = server.call("sanding_remember", {})
        assert error and text == "The tool call failed. Check the arguments and try again."

        error, text = server.call("sanding_preferences", {"topic": "kopi"})
        assert not error and json.loads(text)["preferences"] == []  # waiting for the owner, not yet used

        error, text = server.call("sanding_reminders", {})
        assert not error and json.loads(text)["available"] is False  # reminder access is a separate consent

        error, text = server.call("sanding_weather", {"days": 1})
        assert not error and json.loads(text)["available"] is False  # capability is off by default

        error, text = server.call("sanding_search", {"query": "secret query phrase"})
        assert not error and json.loads(text)["available"] is False  # capability is off by default

        error, text = server.call("delete_everything", {"x": 1})
        assert error and text == "Unknown tool."
    finally:
        server.close()

    with session_scope() as s:  # the worker's next tick files the queued suggestion
        assert memory.file_next_suggestion(s)
    session.expire_all()
    assert [m.status for m in session.scalars(select(Memory))] == ["candidate"]
    audited = [(e.action, e.outcome, e.detail.get("reason"))
               for e in session.scalars(select(AuditEvent).where(AuditEvent.action.like("tool.%"))
                                        .order_by(AuditEvent.at, AuditEvent.id))]
    assert audited == [("tool.sanding_remember", "ok", "queued"),
                       ("tool.sanding_remember", "rejected", "failed"),
                       ("tool.sanding_preferences", "ok", None),
                       ("tool.sanding_reminders", "denied", "access_disabled"),
                       ("tool.sanding_weather", "denied", "grant_disabled"),
                       ("tool.sanding_search", "denied", "grant_disabled"),
                       ("tool.unknown", "rejected", "unknown_tool")]
    assert all("delete_everything" not in json.dumps(e.detail) and "kopi" not in json.dumps(e.detail)
               and "secret query" not in json.dumps(e.detail)
               for e in session.scalars(select(AuditEvent)))
