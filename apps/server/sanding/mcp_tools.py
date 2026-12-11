"""Read-only Sanding tools for the factory XiaoZhi agent (ADR 0001, CAP-01 slice).

Runs as a stdio MCP server under sanding.mcp_connector. Reminder text leaves
Sanding only when the owner has enabled robot reminder access in the console.
Each call is audited without reminder text, transcripts or credentials.
"""

import logging
import re
import sys
from datetime import timedelta

from sqlalchemy import select

from . import services
from .config import settings
from .db import session_scope
from .models import Owner
from .scheduling import in_quiet_hours, utcnow
from .timefmt import label

log = logging.getLogger("sanding.mcp_tools")
TOOL = "sanding_reminders"
DESCRIPTION = """Get the owner's Sanding reminders: those due now and those coming up in the next 7 days.
Use when the user asks about their reminders, schedule or what they need to do.
Reminders change at any time: call this tool again for every such request and never reuse an earlier answer.
Read reminder titles exactly as returned and say the times in the owner's local time.
If some reminders are held for quiet hours, say only how many, not what they are."""
_FIELD = re.compile(r"[A-Za-z0-9_]{1,32}")


def clean_fields(arguments) -> dict:
    """Argument names come from the vendor: keep a bounded, safe summary, never values."""
    names = sorted(str(key) for key in (arguments or {}))
    return {"argument_count": len(names),
            "argument_fields": [name if _FIELD.fullmatch(name) else "<invalid>" for name in names[:10]]}


def audit_call(username: str, outcome: str, reason: str, fields: dict) -> None:
    """Audit a call that was refused before reaching the owner's data (unknown tool, no owner)."""
    with session_scope() as session:
        owner = session.scalar(select(Owner).where(Owner.username == username)) if username else None
        services.audit(session, actor="robot_tool", action=f"tool.{TOOL}", outcome=outcome,
                       owner_id=owner.id if owner else None, reason=reason, **fields)


def reminders_for(username: str, fields: dict | list) -> dict:
    if isinstance(fields, list):
        fields = clean_fields(dict.fromkeys(fields))
    with session_scope() as session:
        owner = session.scalar(select(Owner).where(Owner.username == username)) if username else None
        if owner is None:
            services.audit(session, actor="robot_tool", action=f"tool.{TOOL}", outcome="denied",
                           reason="no_owner_configured", **fields)
            return {"available": False, "message": "Sanding has no owner configured for the robot."}
        workspace = services.personal_workspace(session, owner)
        if not (owner.robot_reminder_access and owner.robot_access_approved_at):
            services.audit(session, actor="robot_tool", action=f"tool.{TOOL}", outcome="denied", owner_id=owner.id,
                           workspace_id=workspace.id, reason="access_disabled", **fields)
            return {"available": False,
                    "message": "Robot access to Sanding reminders is turned off. The owner can enable it in the Sanding console."}
        tz, now = owner.timezone, utcnow()
        quiet = in_quiet_hours(now, tz, owner.quiet_start, owner.quiet_end)
        # Speech during quiet hours needs the reminder's own opt-in (BEHAVIOR.md); hidden ones never leave Sanding.
        speakable = lambda reminder: reminder.robot_visible and (not quiet or reminder.speak_in_quiet_hours)
        due_rows = services.due_now(session, owner, limit=20, now=now)
        soon_rows = services.upcoming(session, owner, within=timedelta(days=7), limit=20, now=now)
        due_items = [(occurrence, reminder) for occurrence, reminder in due_rows if speakable(reminder)][:5]
        soon_items = [reminder for reminder in soon_rows if speakable(reminder)][:5]
        held = sum(1 for reminder in [*(r for _, r in due_rows), *soon_rows] if reminder.robot_visible and not speakable(reminder))
        due = [{"title": reminder.title, "was_due": label(occurrence.scheduled_at, tz)} for occurrence, reminder in due_items]
        soon = [{"title": reminder.title, "due": label(reminder.next_due_at, tz),
                 "repeats": reminder.recurrence if reminder.recurrence != "none" else "no"} for reminder in soon_items]
        services.audit(session, actor="robot_tool", action=f"tool.{TOOL}", owner_id=owner.id, workspace_id=workspace.id,
                       due_count=len(due), upcoming_count=len(soon), held_for_quiet_hours=held, quiet_hours=quiet,
                       **fields)
        summary = (f"{len(due)} due now, {len(soon)} upcoming in the next 7 days." if due or soon
                   else "No reminders are due now or in the next 7 days.")
        if held:
            summary += f" {held} more held until quiet hours end; they can be seen in the Sanding console."
        return {"available": True, "now": label(now, tz), "due_now": due, "upcoming": soon,
                "held_for_quiet_hours": held, "summary": summary}


def serve() -> None:
    from mcp.server.fastmcp import FastMCP
    from mcp.server.fastmcp.exceptions import ToolError

    username = settings().mcp_owner
    received = {"fields": clean_fields({})}

    class ScopedMCP(FastMCP):
        async def call_tool(self, name, arguments):
            received["fields"] = clean_fields(arguments)
            if name != TOOL:  # the vendor's tool name is never logged or stored
                audit_call(username, "rejected", "unknown_tool", received["fields"])
                raise ToolError("Unknown tool.")
            return await super().call_tool(name, arguments)

    mcp = ScopedMCP("Sanding", log_level="WARNING")

    @mcp.tool(name=TOOL, description=DESCRIPTION)
    def sanding_reminders() -> dict:
        return reminders_for(username, received["fields"])

    mcp.run(transport="stdio")


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    serve()
