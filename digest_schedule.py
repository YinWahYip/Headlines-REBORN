"""Digest scheduling: either every N hours, or daily at a set local time.

All datetimes passed in and returned here are naive UTC, matching how
last_posted_at is stored in the database.
"""
import json
import re
from email.utils import parsedate_to_datetime
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

DEFAULT_TZ = "America/New_York"
DEFAULT_INTERVAL_HOURS = 12

# Interval mode: a check that lands this close before the due time counts as due.
INTERVAL_GRACE = timedelta(seconds=30)
# Daily mode: if the bot was down (or had nothing to post) at the set time,
# it still posts if it gets the chance within this window, then waits for tomorrow.
DAILY_CATCH_UP = timedelta(hours=1)

TZ_ALIASES = {
    "et": "America/New_York", "est": "America/New_York", "edt": "America/New_York",
    "eastern": "America/New_York",
    "ct": "America/Chicago", "cst": "America/Chicago", "cdt": "America/Chicago",
    "central": "America/Chicago",
    "mt": "America/Denver", "mst": "America/Denver", "mdt": "America/Denver",
    "mountain": "America/Denver",
    "pt": "America/Los_Angeles", "pst": "America/Los_Angeles", "pdt": "America/Los_Angeles",
    "pacific": "America/Los_Angeles",
    "utc": "UTC", "gmt": "UTC",
}

# Shown first in the /settime timezone autocomplete.
COMMON_TIMEZONES = [
    ("Eastern (ET)", "America/New_York"),
    ("Central (CT)", "America/Chicago"),
    ("Mountain (MT)", "America/Denver"),
    ("Pacific (PT)", "America/Los_Angeles"),
    ("UTC", "UTC"),
    ("London", "Europe/London"),
    ("Central Europe", "Europe/Berlin"),
    ("China / Singapore", "Asia/Shanghai"),
    ("Japan", "Asia/Tokyo"),
]

_ALL_TZ = None


def all_timezones() -> list[str]:
    global _ALL_TZ
    if _ALL_TZ is None:
        _ALL_TZ = sorted(available_timezones())
    return _ALL_TZ


def parse_timezone(text: str | None) -> str | None:
    """Turn 'EST', 'eastern', 'america/new_york' etc. into an IANA name, or None if unknown."""
    if not text or not text.strip():
        return DEFAULT_TZ
    key = text.strip()
    if key.lower() in TZ_ALIASES:
        return TZ_ALIASES[key.lower()]
    for name in all_timezones():
        if name.lower() == key.lower():
            return name
    try:
        ZoneInfo(key)
        return key
    except (ZoneInfoNotFoundError, ValueError):
        return None


_TIME_RE = re.compile(r"^(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s*m?\.?$|^(\d{1,2}):(\d{2})$", re.I)


def parse_time(text: str) -> str | None:
    """Turn '7am', '7:30 PM', '19:30' into 'HH:MM' (24h), or None if it can't be read."""
    m = _TIME_RE.match(text.strip())
    if not m:
        return None
    if m.group(3):  # 12-hour with am/pm
        hour, minute = int(m.group(1)), int(m.group(2) or 0)
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if m.group(3).lower() == "p" else 0)
    else:
        hour, minute = int(m.group(4)), int(m.group(5))
    if hour > 23 or minute > 59:
        return None
    return f"{hour:02d}:{minute:02d}"


def _slot_on(day, post_time: str, tz: ZoneInfo) -> datetime:
    """The UTC (naive) moment of post_time on a given local date."""
    hh, mm = map(int, post_time.split(":"))
    local = datetime.combine(day, time(hh, mm), tzinfo=tz)
    return local.astimezone(timezone.utc).replace(tzinfo=None)


def _local_now(now: datetime, tz: ZoneInfo) -> datetime:
    return now.replace(tzinfo=timezone.utc).astimezone(tz)


def latest_daily_slot(post_time: str, tz_name: str, now: datetime) -> datetime:
    """Most recent occurrence of post_time at or before now."""
    tz = ZoneInfo(tz_name)
    today = _local_now(now, tz).date()
    slot = _slot_on(today, post_time, tz)
    return slot if slot <= now else _slot_on(today - timedelta(days=1), post_time, tz)


def next_daily_slot(post_time: str, tz_name: str, now: datetime) -> datetime:
    """Next occurrence of post_time strictly after now."""
    tz = ZoneInfo(tz_name)
    today = _local_now(now, tz).date()
    slot = _slot_on(today, post_time, tz)
    return slot if slot > now else _slot_on(today + timedelta(days=1), post_time, tz)


def due_post_time(sub: dict, now: datetime) -> datetime | None:
    """If this subscription should post now, return the timestamp to save as last_posted_at."""
    last_posted = sub.get("last_posted_at")
    last = datetime.fromisoformat(last_posted) if last_posted else None

    post_time = sub.get("post_time")
    if post_time:
        slot = latest_daily_slot(post_time, sub.get("tz_name") or DEFAULT_TZ, now)
        if now - slot > DAILY_CATCH_UP:
            return None  # missed today's slot; wait for tomorrow
        if last and last >= slot:
            return None  # already posted for this slot
        return now

    interval = timedelta(hours=sub.get("interval_hours") or DEFAULT_INTERVAL_HOURS)
    if not last:
        return now
    due_at = last + interval
    if now + INTERVAL_GRACE < due_at:
        return None
    # Anchor to the schedule, not to when this post went out, so it doesn't
    # drift later each day; reset if we fell a full interval behind.
    return due_at if now - due_at < interval else now


def next_post_at(sub: dict, now: datetime) -> datetime | None:
    """When the next automatic digest is expected (naive UTC), for /status."""
    post_time = sub.get("post_time")
    if post_time:
        return next_daily_slot(post_time, sub.get("tz_name") or DEFAULT_TZ, now)
    last_posted = sub.get("last_posted_at")
    if not last_posted:
        return None
    return datetime.fromisoformat(last_posted) + timedelta(hours=sub.get("interval_hours") or DEFAULT_INTERVAL_HOURS)


def format_local(dt_utc: datetime, tz_name: str, fmt: str = "%b %d %I:%M %p %Z") -> str:
    return _local_now(dt_utc, ZoneInfo(tz_name)).strftime(fmt).replace(" 0", " ")


def describe(sub: dict) -> str:
    """Human description of the schedule, e.g. 'daily at 7:30 AM EST' or 'every 12h'."""
    post_time = sub.get("post_time")
    if post_time:
        tz_name = sub.get("tz_name") or DEFAULT_TZ
        slot = next_daily_slot(post_time, tz_name, datetime.utcnow())
        return f"daily at {format_local(slot, tz_name, '%I:%M %p %Z').lstrip('0')}"
    return f"every {sub.get('interval_hours') or DEFAULT_INTERVAL_HOURS}h"


# ── Picking stories for a digest ──────────────────────────────────────────────

def window_hours(sub: dict) -> int:
    """How far back a digest looks: the time since the previous scheduled digest."""
    if sub.get("post_time"):
        return 24
    return sub.get("interval_hours") or DEFAULT_INTERVAL_HOURS


def _to_utc(text: str | None) -> datetime | None:
    """Parse an RSS date ('Wed, 17 Dec 2026 12:00:00 GMT') or ISO string to naive UTC."""
    if not text:
        return None
    for parse in (parsedate_to_datetime, datetime.fromisoformat):
        try:
            dt = parse(text)
        except (TypeError, ValueError, IndexError):
            continue
        if dt is None:
            continue
        if dt.tzinfo:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    return None


def pick_stories(rows: list[dict], window: int, now: datetime) -> list[dict]:
    """From get_digest_candidates rows, keep stories with an article published in the
    window, ranked by how many outlets covered them, then by most recent."""
    cutoff = now - timedelta(hours=window)
    clusters: dict[int, dict] = {}
    newest: dict[int, datetime] = {}
    for r in rows:
        cid = r["id"]
        clusters.setdefault(cid, {k: v for k, v in r.items() if not k.startswith("article_")})
        published = _to_utc(r.get("article_published_at")) or _to_utc(r.get("article_seen_at"))
        if published and (cid not in newest or published > newest[cid]):
            newest[cid] = published

    def n_outlets(c):
        outlets = json.loads(c["outlets"]) if isinstance(c["outlets"], str) else c["outlets"]
        return len(outlets)

    fresh = [c for cid, c in clusters.items() if newest.get(cid) and newest[cid] >= cutoff]
    fresh.sort(key=lambda c: (n_outlets(c), newest[c["id"]]), reverse=True)
    return fresh
