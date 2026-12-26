"""Time zones, clock parsing and formatting."""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


DISPLAY_TIMEZONE = "system"


def set_display_timezone(name: str) -> None:
    global DISPLAY_TIMEZONE
    DISPLAY_TIMEZONE = name


def display_timezone():
    if DISPLAY_TIMEZONE == "system":
        return datetime.now().astimezone().tzinfo
    try:
        return ZoneInfo(DISPLAY_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError):
        return datetime.now().astimezone().tzinfo


def local_time(value: str | None) -> str:
    if not value:
        return "неизвестно"
    return datetime.fromisoformat(value).astimezone(display_timezone()).strftime("%Y-%m-%d %H:%M:%S")


def duration_text(seconds: int) -> str:
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours} ч {minutes} мин {seconds} с"


def local_midnight_utc(day: date) -> str:
    """UTC timestamp of the start of a calendar day in the display timezone."""
    midnight = datetime(day.year, day.month, day.day)
    if DISPLAY_TIMEZONE == "system":
        midnight = midnight.astimezone()
    else:
        midnight = midnight.replace(tzinfo=display_timezone())
    return midnight.astimezone(timezone.utc).isoformat(timespec="seconds")


def normalize_clock(value: str) -> str:
    """Return a zero-padded HH:MM; schedule checks compare these as strings."""
    match = re.fullmatch(r"([0-9]{1,2}):([0-9]{1,2})", value.strip())
    if not match:
        raise ValueError("Ожидается время ЧЧ:ММ")
    hours, minutes = int(match[1]), int(match[2])
    if hours > 23 or minutes > 59:
        raise ValueError("Ожидается время ЧЧ:ММ")
    return f"{hours:02d}:{minutes:02d}"
