"""Human-readable times in the owner's timezone."""

from datetime import datetime
from zoneinfo import ZoneInfo

ABBREVIATIONS = {"Asia/Jakarta": "WIB", "Asia/Makassar": "WITA", "Asia/Jayapura": "WIT"}


def local(moment: datetime | None, tz_name: str) -> datetime | None:
    return moment.astimezone(ZoneInfo(tz_name)) if moment else None


def label(moment: datetime | None, tz_name: str) -> str:
    if moment is None:
        return "—"
    value = local(moment, tz_name)
    zone = ABBREVIATIONS.get(tz_name) or value.tzname() or tz_name
    return f"{value:%a %d %b %Y %H:%M} {zone}"


def input_value(moment: datetime | None, tz_name: str) -> str:
    """Value for an HTML datetime-local input."""
    return local(moment, tz_name).strftime("%Y-%m-%dT%H:%M") if moment else ""
