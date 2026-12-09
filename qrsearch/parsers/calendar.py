"""Parse award-calendar responses (lowest Avios per day) into CalendarDay records.

Handles lists of day objects (``[{"date": "2027-03-01", "avios": 35000}, ...]``),
objects keyed by date (``{"2027-03-01": {...}}``), per-cabin prices inside a
day (``{"date": ..., "business": {"avios": ...}}`` or ``"cabins": [...]``) and
explicit "no availability" days.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

from ..models import CalendarDay
from .util import (
    CABIN_KEYS,
    SOLD_OUT_KEYS,
    as_int,
    as_number,
    cabin_from_text,
    direct_avios,
    get_ci,
    normalize_cabin,
    to_date,
    walk,
)

DATE_KEYS = (
    "date", "departureDate", "day", "travelDate", "flightDate", "calendarDate", "outboundDate", "departureDay",
    "localDate", "departure", "dateTime",
)
_TRUE_KEYS = ("available", "isAvailable", "hasAvailability", "hasFlights", "hasSeats", "bookable", "isBookable")
_UNAVAILABLE = {
    "soldout", "sold_out", "unavailable", "not_available", "notavailable", "noflights", "no_flights", "none",
    "closed", "noavailability", "no_availability", "waitlist", "nofare", "no_fare",
}
_AVAILABLE = {"available", "open", "ok", "bookable", "lowest", "cheapest"}


def _availability(node: dict) -> bool | None:
    for k in _TRUE_KEYS:
        v = get_ci(node, (k,))
        if isinstance(v, bool):
            return v
    for k in SOLD_OUT_KEYS:
        if get_ci(node, (k,)) is True:
            return False
    status = get_ci(node, ("status", "availabilityStatus", "availability"))
    if isinstance(status, dict):
        status = get_ci(status, ("value", "code"))
    if isinstance(status, str):
        s = re.sub(r"[^a-z_]", "", status.lower())
        if s in _UNAVAILABLE:
            return False
        if s in _AVAILABLE:
            return True
    return None


def _taxes(node: dict) -> tuple[float | None, str | None]:
    for k, v in node.items():
        if isinstance(k, str) and re.search(r"tax|fee|surcharge", k, re.I):
            if isinstance(v, dict):
                amount = as_number(get_ci(v, ("amount", "total", "value")))
                cur = get_ci(v, ("currency", "currencyCode"))
            else:
                amount, cur = as_number(v), get_ci(node, ("currency", "currencyCode"))
            if amount is not None:
                return amount, cur if isinstance(cur, str) else None
    return None, None


def _entries(entry: Any, day: date) -> list[CalendarDay]:
    ds = day.isoformat()
    if not isinstance(entry, dict):
        n = as_int(entry)
        if n is not None and n >= 100 and not isinstance(entry, bool):
            return [CalendarDay(ds, "", n, True)]
        return []
    entry_avail = _availability(entry)
    entry_cabin = normalize_cabin(get_ci(entry, CABIN_KEYS)) or ""
    out: list[CalendarDay] = []
    for path, node in walk(entry):
        if not isinstance(node, dict):
            continue
        container = next((k for k in reversed(path) if isinstance(k, str)), None)
        amounts = direct_avios(node, container)
        if not amounts:
            continue
        cabin = (normalize_cabin(get_ci(node, CABIN_KEYS))
                 or next((cabin_from_text(k) for k in path if isinstance(k, str) and cabin_from_text(k)), None)
                 or next((cabin_from_text(k) for _v, k in amounts if cabin_from_text(k)), None)
                 or entry_cabin)
        avail = _availability(node)
        if avail is None:
            avail = entry_avail if entry_avail is not None else True
        taxes, cur = _taxes(node)
        label = get_ci(node, ("fareType", "awardType", "tier", "fareFamily", "pricingType", "label"))
        out.append(CalendarDay(ds, cabin, min(v for v, _k in amounts), avail, taxes, cur,
                               label if isinstance(label, str) else None))
    if not out and entry_avail is False:
        out.append(CalendarDay(ds, entry_cabin, None, False))
    return out


def parse_calendar(payload: Any, *, today: date | None = None, horizon_days: int = 420) -> list[CalendarDay]:
    today = today or date.today()
    lo, hi = today - timedelta(days=3), today + timedelta(days=horizon_days)
    found: dict[tuple[str, str], CalendarDay] = {}

    def put(d: CalendarDay) -> None:
        key = (d.date, d.cabin)
        cur = found.get(key)
        if cur is None:
            found[key] = d
            return
        cur.available = cur.available or d.available
        if d.avios is not None and (cur.avios is None or d.avios < cur.avios):
            cur.avios, cur.taxes, cur.currency, cur.label = d.avios, d.taxes, d.currency, d.label

    for _path, node in walk(payload):
        if not isinstance(node, dict):
            continue
        dated = [(k, to_date(k)) for k in node if isinstance(k, str)]
        dated = [(k, d) for k, d in dated if d]
        if len(dated) >= 2:
            for k, d in dated:
                if lo <= d <= hi:
                    for day in _entries(node[k], d):
                        put(day)
            continue
        day = None
        for k in DATE_KEYS:
            v = get_ci(node, (k,))
            if isinstance(v, str):
                day = to_date(v)
                if day:
                    break
        if day and lo <= day <= hi:
            for entry in _entries(node, day):
                put(entry)
    return sorted(found.values(), key=lambda d: (d.date, d.cabin))
