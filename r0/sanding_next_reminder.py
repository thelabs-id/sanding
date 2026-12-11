"""Sanding R0 factory voice MCP experiment: one read-only synthetic tool.

Runs as a stdio MCP server under the XiaoZhi connector (mcp_pipe.py), which
dials the StackChan World access point. See docs/FACTORY-VOICE-MCP.md.

The tool returns a synthetic reminder from a fixture file on the VPS and
appends one redacted audit line per discovery or invocation. It never reads
MCP_ENDPOINT and never logs argument values, transcripts or credentials.

Set a fresh speakable label between turns:
    python sanding_next_reminder.py --new-label
"""

import argparse
import json
import os
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

FIXTURE = Path(os.getenv("SANDING_MCP_FIXTURE", "/etc/sanding/mcp-fixture.json"))
AUDIT = Path(os.getenv("SANDING_MCP_AUDIT", "/var/lib/sanding-mcp/audit.jsonl"))
TOOL = "sanding_next_reminder"
COLORS = ("red", "orange", "yellow", "green", "blue", "purple", "silver", "golden")
THINGS = ("lantern", "notebook", "teapot", "bicycle", "umbrella", "compass", "kite", "violin")


def now():
    return datetime.now(timezone.utc)


def audit(event, **fields):
    record = {"ts": now().isoformat(timespec="milliseconds"), "event": event, "tool": TOOL, **fields}
    AUDIT.parent.mkdir(parents=True, exist_ok=True)
    with AUDIT.open("a", encoding="utf-8") as log:
        log.write(json.dumps(record, ensure_ascii=False) + "\n")
    # stderr reaches the connector's journal; stdout is reserved for MCP traffic.
    print(f"[sanding-mcp] {json.dumps(record, ensure_ascii=False)}", file=sys.stderr, flush=True)


def read_fixture():
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    label = str(data["label"]).strip()
    if not label or len(label) > 40:
        raise ValueError("fixture label must be 1-40 characters")
    return {"label": label, "due_utc": str(data.get("due_utc", "")), "fixture_id": str(data.get("fixture_id", ""))}


def new_label():
    rng = random.SystemRandom()
    current = None
    if FIXTURE.exists():
        current = json.loads(FIXTURE.read_text(encoding="utf-8")).get("label")
    label = current
    while label == current:
        label = f"{rng.choice(COLORS)} {rng.choice(THINGS)}"
    fixture = {
        "label": label,
        "due_utc": (now() + timedelta(hours=1)).replace(second=0, microsecond=0).isoformat(),
        "fixture_id": now().strftime("%Y%m%dT%H%M%SZ"),
    }
    tmp = FIXTURE.with_suffix(".tmp")
    tmp.write_text(json.dumps(fixture) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o640)
    tmp.replace(FIXTURE)
    return fixture


def serve():
    from mcp.server.fastmcp import FastMCP

    class AuditedMCP(FastMCP):
        async def list_tools(self):
            tools = await super().list_tools()
            audit("discovery", listed=[tool.name for tool in tools])
            return tools

        async def call_tool(self, name, arguments):
            fields = sorted((arguments or {}).keys())
            received["fields"] = fields
            if name != TOOL:
                audit("rejected", requested=name[:64], argument_fields=fields)
            try:
                result = await super().call_tool(name, arguments)
            except Exception as error:
                audit("error", requested=name[:64], argument_fields=fields, error=type(error).__name__)
                raise
            return result

    mcp = AuditedMCP("Sanding")
    received = {"fields": []}

    @mcp.tool(name=TOOL)
    def sanding_next_reminder() -> dict:
        """Get the owner's next Sanding test reminder from the Sanding server.

        Use only when the user explicitly asks for their Sanding test reminder.
        The value changes over time: call this tool again for every such request
        and never reuse an earlier answer from the conversation.
        Returns synthetic test data: a short label and its due time in UTC.
        Read the label aloud exactly as returned.
        """
        fixture = read_fixture()
        audit("invocation", argument_fields=received["fields"], result_label=fixture["label"],
              fixture_id=fixture["fixture_id"])
        return {
            "reminder": f"Sanding test reminder: {fixture['label']}",
            "label": fixture["label"],
            "due_utc": fixture["due_utc"],
            "synthetic": True,
        }

    mcp.run(transport="stdio")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--new-label", action="store_true", help="write a fresh synthetic label to the fixture and exit")
    args = parser.parse_args()
    if args.new_label:
        print(json.dumps(new_label()))
    else:
        serve()


if __name__ == "__main__":
    main()
