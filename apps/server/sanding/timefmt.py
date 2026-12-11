"""Human-readable times in the owner's timezone."""

from datetime import datetime, timedelta
from typing import overload
from zoneinfo import ZoneInfo

ABBREVIATIONS = {"Asia/Jakarta": "WIB", "Asia/Makassar": "WITA", "Asia/Jayapura": "WIT"}


@overload
def local(moment: datetime, tz_name: str) -> datetime: ...
@overload
def local(moment: None, tz_name: str) -> None: ...
def local(moment: datetime | None, tz_name: str) -> datetime | None:
    return moment.astimezone(ZoneInfo(tz_name)) if moment else None


def zone(tz_name: str, moment: datetime | None = None) -> str:
    if tz_name in ABBREVIATIONS:
        return ABBREVIATIONS[tz_name]
    value = local(moment or datetime.now(ZoneInfo(tz_name)), tz_name)
    return value.tzname() or tz_name


def label(moment: datetime | None, tz_name: str) -> str:
    if moment is None:
        return "—"
    value = local(moment, tz_name)
    return f"{value:%a %d %b %Y %H:%M} {zone(tz_name, moment)}"


def clock(moment: datetime | None, tz_name: str) -> str:
    return local(moment, tz_name).strftime("%H:%M") if moment else "—"


def day(moment: datetime | None, tz_name: str, now: datetime | None = None) -> str:
    """'Today', 'Tomorrow', 'Yesterday' or 'Sat 13 Dec'."""
    if moment is None:
        return "—"
    value = local(moment, tz_name).date()
    today = local(now or datetime.now(ZoneInfo(tz_name)), tz_name).date()
    names = {today: "Today", today + timedelta(days=1): "Tomorrow", today - timedelta(days=1): "Yesterday"}
    return names.get(value) or local(moment, tz_name).strftime("%a %d %b")


def when(moment: datetime | None, tz_name: str, now: datetime | None = None) -> str:
    """'Today 09:00' or 'Sat 13 Dec 09:00'."""
    return f"{day(moment, tz_name, now)} {clock(moment, tz_name)}" if moment else "—"


def phrase(moment: datetime | None, tz_name: str, now: datetime | None = None) -> str:
    """For sentences: 'today at 09:00', 'tomorrow at 09:00', 'on Sat 13 Dec at 09:00'."""
    if moment is None:
        return "—"
    d = day(moment, tz_name, now)
    lead = d.lower() if d in ("Today", "Tomorrow", "Yesterday") else f"on {d}"
    return f"{lead} at {clock(moment, tz_name)}"


def dateline(now: datetime, tz_name: str) -> str:
    value = local(now, tz_name)
    return f"{value:%a %d %b %Y · %H:%M}".upper() + f" {zone(tz_name, now)}"


def part_of_day(now: datetime, tz_name: str) -> str:
    hour = local(now, tz_name).hour
    return "morning" if 4 <= hour < 12 else "afternoon" if hour < 17 else "evening" if hour < 22 else "night"


def edit_value(reminder, tz_name: str) -> str:
    """datetime-local value for editing a reminder: the date of its next occurrence at the wall time
    the owner chose (its anchor), not the normalized instant, which differs inside a DST gap."""
    from .scheduling import wall_time

    moment = reminder.next_due_at or reminder.first_due_at
    normalized = input_value(moment, tz_name)
    if reminder.timezone != tz_name:
        return normalized
    candidate = f"{local(moment, tz_name):%Y-%m-%d}T{wall_time(reminder):%H:%M}"
    # Show the anchor only if it names this same instant; when a DST gap crosses midnight the
    # normalized occurrence can fall on the next date, and date + anchor would be a different day.
    typed = datetime.fromisoformat(candidate).replace(tzinfo=ZoneInfo(tz_name))
    return candidate if typed.astimezone(moment.tzinfo) == moment else normalized


def input_value(moment: datetime | None, tz_name: str) -> str:
    """Value for an HTML datetime-local input."""
    return local(moment, tz_name).strftime("%Y-%m-%dT%H:%M") if moment else ""
