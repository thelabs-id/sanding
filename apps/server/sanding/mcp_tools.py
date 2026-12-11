"""Read-only Sanding tools for the factory XiaoZhi agent (ADR 0001, CAP-01 slice).

Runs as a stdio MCP server under sanding.mcp_connector. Reminder text leaves
Sanding only when the owner has enabled robot reminder access in the console.
Each call is audited without reminder text, transcripts or credentials.
"""

import logging
import sys
from datetime import timedelta

from sqlalchemy import select

from . import services
from .config import settings
from .db import session_scope
from .models import Owner
from .scheduling import utcnow
from .timefmt import label

log = logging.getLogger("sanding.mcp_tools")
TOOL = "sanding_reminders"
DESCRIPTION = """Get the owner's Sanding reminders: those due now and those coming up in the next 7 days.
Use when the user asks about their reminders, schedule or what they need to do.
Reminders change at any time: call this tool again for every such request and never reuse an earlier answer.
Read reminder titles exactly as returned and say the times in the owner's local time."""


def reminders_for(username: str, argument_fields: list[str]) -> dict:
    with session_scope() as session:
        owner = session.scalar(select(Owner).where(Owner.username == username)) if username else None
        if owner is None:
            return {"available": False, "message": "Sanding has no owner configured for the robot."}
        workspace = services.personal_workspace(session, owner)
        if not owner.robot_reminder_access:
            services.audit(session, actor="robot_tool", action=f"tool.{TOOL}", outcome="denied", owner_id=owner.id,
                           workspace_id=workspace.id, argument_fields=argument_fields, reason="access_disabled")
            return {"available": False,
                    "message": "Robot access to Sanding reminders is turned off. The owner can enable it in the Sanding console."}
        tz = owner.timezone
        now = utcnow()
        due = [{"title": reminder.title, "was_due": label(occurrence.scheduled_at, tz)}
               for occurrence, reminder in services.due_now(session, owner, limit=5)]
        soon = [{"title": reminder.title, "due": label(reminder.next_due_at, tz),
                 "repeats": reminder.recurrence if reminder.recurrence != "none" else "no"}
                for reminder in services.upcoming(session, owner, within=timedelta(days=7), limit=5, now=now)]
        services.audit(session, actor="robot_tool", action=f"tool.{TOOL}", owner_id=owner.id, workspace_id=workspace.id,
                       argument_fields=argument_fields, due_count=len(due), upcoming_count=len(soon))
        return {"available": True, "now": label(now, tz), "due_now": due, "upcoming": soon,
                "summary": (f"{len(due)} due now, {len(soon)} upcoming in the next 7 days." if due or soon
                            else "No reminders are due now or in the next 7 days.")}


def serve() -> None:
    from mcp.server.fastmcp import FastMCP

    username = settings().mcp_owner
    received = {"fields": []}

    class ScopedMCP(FastMCP):
        async def call_tool(self, name, arguments):
            received["fields"] = sorted((arguments or {}).keys())[:20]
            if name != TOOL:
                log.warning("rejected unknown tool %r", name[:64])
            return await super().call_tool(name, arguments)

    mcp = ScopedMCP("Sanding")

    @mcp.tool(name=TOOL, description=DESCRIPTION)
    def sanding_reminders() -> dict:
        return reminders_for(username, received["fields"])

    mcp.run(transport="stdio")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    serve()
