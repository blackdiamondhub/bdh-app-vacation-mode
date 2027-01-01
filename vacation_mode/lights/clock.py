"""Lodge time for the evening lights.

Times are stored in UTC and planned in the hub's configured time zone (the
Location setting's IANA name). A missing or unknown zone is an error, never a
silent fall back to UTC: :func:`zone` raises :class:`TzError` and nothing is
planned. Tests replace :func:`now` and :func:`zone`.
"""
import threading
import time as _time
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC = timezone.utc
TZ_TTL = 300

# An evening runs from noon to noon: work after midnight belongs to the
# previous evening. No light is turned on after 01:00, and turning off what it
# still controls is retried until 02:00.
EVENING_STARTS = time(12, 0)
START_CUTOFF = time(1, 0)
OFF_CUTOFF = time(2, 0)

_cache = {"at": 0.0, "zone": None}
_lock = threading.Lock()


class TzError(Exception):
    """The hub's time zone isn't set (``reason="not_set"``) or isn't known (``"unknown"``)."""

    def __init__(self, reason, name=""):
        super().__init__(f"time zone {reason}: {name!r}")
        self.reason, self.name = reason, name


def now():
    return datetime.now(UTC)


def zone_from_name(name):
    name = (name or "").strip()
    if not name:
        raise TzError("not_set")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise TzError("unknown", name) from exc


def zone():
    """The hub's zone as a ZoneInfo (cached for a few minutes), else TzError."""
    with _lock:
        if _cache["zone"] is not None and _time.monotonic() - _cache["at"] < TZ_TTL:
            return _cache["zone"]
    from bdh_sdk.location import location
    where = location()
    z = zone_from_name(where.timezone if where else "")
    with _lock:
        _cache.update(zone=z, at=_time.monotonic())
    return z


def reset():
    with _lock:
        _cache.update(zone=None, at=0.0)


def evening_of(when, tz):
    """The evening (a date) that ``when`` belongs to: noon to noon, lodge time."""
    local = when.astimezone(tz)
    return local.date() if local.time() >= EVENING_STARTS else local.date() - timedelta(days=1)


def at(evening, clock_time, tz, next_day=False):
    """UTC instant of ``clock_time`` lodge time on ``evening`` (or the morning after)."""
    day = evening + timedelta(days=1) if next_day else evening
    return datetime.combine(day, clock_time).replace(tzinfo=tz).astimezone(UTC)


def start_cutoff(evening, tz):
    return at(evening, START_CUTOFF, tz, next_day=True)


def off_cutoff(evening, tz):
    return at(evening, OFF_CUTOFF, tz, next_day=True)


def hm(dt, tz):
    """'5:31 PM' lodge time."""
    d = dt.astimezone(tz)
    return f"{d.hour % 12 or 12}:{d.minute:02d} {'AM' if d.hour < 12 else 'PM'}"


def parse_date(value):
    return value if isinstance(value, date) else date.fromisoformat(value)
