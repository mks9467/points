"""Combine indexed legs (Origin->hub, hub->Destination) into connecting itineraries.

A connection is "confirmed" when an end-to-end search of the same origin,
destination and date offered exactly those flights as a saver award, "likely"
when only the legs are known (no end-to-end search yet, or it is older than
the legs), and "split" when the end-to-end search did not offer it as one
saver award (it may still be bookable as two separate awards).
"""

from __future__ import annotations

import bisect
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from .config import Config
from .db import DB, parse_iso
from .models import parse_dt

STATUS_RANK = {"confirmed": 0, "likely": 1, "split": 2}
STALE_AFTER = timedelta(hours=24)  # an end-to-end search this much older than the legs no longer settles it


@dataclass
class Connection:
    origin: str
    hub: str
    destination: str
    date: str  # local departure date of the first leg
    cabin: str
    leg1: sqlite3.Row
    leg2: sqlite3.Row
    layover_min: int
    seats: int | None
    status: str = "likely"  # confirmed | likely | split
    through: sqlite3.Row | None = None  # the end-to-end offer confirming it
    options: int = 1  # connections that day (when only the best is kept)

    @property
    def flights(self) -> str:
        return f"{self.leg1['flights']} {self.leg2['flights']}"

    @property
    def avios_legs(self) -> int:
        return int(self.leg1["avios"] or 0) + int(self.leg2["avios"] or 0)

    @property
    def avios(self) -> int:
        """The through price when confirmed, else the sum of the two legs (usually higher)."""
        if self.through is not None and self.through["avios"]:
            return int(self.through["avios"])
        return self.avios_legs

    @property
    def checked_at(self) -> str:
        return min(self.leg1["checked_at"], self.leg2["checked_at"])


def _naive(dt: datetime) -> datetime:
    return dt.replace(tzinfo=None)


def _min_seats(a: int | None, b: int | None) -> int | None:
    vals = [x for x in (a, b) if x is not None]
    return min(vals) if vals else None


def stitch(db: DB, cfg: Config, *, origins: list[str], destinations: list[str], hub: str, cabin: str,
           start: str | None = None, end: str | None = None, min_seats: int | None = None,
           verify: bool = True, best_only: bool = False) -> list[Connection]:
    """Saver connections Origin->hub->Destination in the current index.

    Times at the hub are compared as local times (both legs report Doha time).
    """
    origins = [o for o in origins if o != hub]
    destinations = [d for d in destinations if d != hub]
    if not origins or not destinations:
        return []
    leg1 = db.latest_offers(origins=origins, destinations=[hub], cabin=cabin, start=start, end=end,
                            tier="saver", min_seats=min_seats)
    if not leg1:
        return []
    end2 = (date.fromisoformat(end) + timedelta(days=2)).isoformat() if end else None
    leg2 = db.latest_offers(origins=[hub], destinations=destinations, cabin=cabin, start=start, end=end2,
                            tier="saver", min_seats=min_seats)
    by_day: dict[str, list[tuple[datetime, sqlite3.Row]]] = defaultdict(list)
    for row in leg2:
        dep = parse_dt(row["departure"])
        if dep is not None:
            by_day[row["date"]].append((_naive(dep), row))
    for rows in by_day.values():
        rows.sort(key=lambda x: x[0])
    keys = {d: [x[0] for x in rows] for d, rows in by_day.items()}

    snaps: dict = {}
    through: dict[tuple[str, str, str, str], sqlite3.Row] = {}
    if verify:
        snaps = db.snapshot_map(origins=origins, destinations=destinations, cabin=cabin, start=start, end=end)
        for row in db.latest_offers(origins=origins, destinations=destinations, cabin=cabin, start=start, end=end,
                                    tier="saver"):
            key = (row["origin"], row["destination"], row["date"], row["flights"])
            if key not in through or (row["avios"] or 0) < (through[key]["avios"] or 0):
                through[key] = row

    lo, hi = cfg.index.min_connection_minutes, cfg.index.max_connection_minutes
    out: list[Connection] = []
    for a in leg1:
        arr = parse_dt(a["arrival"])
        if arr is None:
            continue
        arr = _naive(arr)
        earliest, latest = arr + timedelta(minutes=lo), arr + timedelta(minutes=hi)
        day = earliest.date()
        while day <= latest.date():
            ds = day.isoformat()
            day += timedelta(days=1)
            rows = by_day.get(ds)
            if not rows:
                continue
            i = bisect.bisect_left(keys[ds], earliest)
            while i < len(rows) and rows[i][0] <= latest:
                dep, b = rows[i]
                i += 1
                conn = Connection(origin=a["origin"], hub=hub, destination=b["destination"], date=a["date"],
                                  cabin=cabin, leg1=a, leg2=b, layover_min=int((dep - arr).total_seconds() // 60),
                                  seats=_min_seats(a["seats"], b["seats"]))
                if verify:
                    _verify(conn, snaps, through)
                out.append(conn)
    if best_only:
        out = best_per_day(out)
    out.sort(key=lambda c: (c.date, c.origin, c.destination, STATUS_RANK[c.status], c.avios, c.layover_min))
    return out


def _verify(conn: Connection, snaps: dict, through: dict) -> None:
    snap = snaps.get((conn.origin, conn.destination, conn.date))
    if snap is None:
        return  # never searched end to end: likely
    row = through.get((conn.origin, conn.destination, conn.date, conn.flights))
    if row is not None:
        conn.status, conn.through = "confirmed", row
        return
    searched, legs = parse_iso(snap["checked_at"]), parse_iso(max(conn.leg1["checked_at"], conn.leg2["checked_at"]))
    if searched is not None and legs is not None and searched < legs - STALE_AFTER:
        return  # end-to-end result predates the legs: still likely until searched again
    conn.status = "split"


def best_per_day(conns: list[Connection]) -> list[Connection]:
    best: dict[tuple[str, str, str], Connection] = {}
    counts: dict[tuple[str, str, str], int] = defaultdict(int)
    for c in conns:
        key = (c.origin, c.destination, c.date)
        counts[key] += 1
        cur = best.get(key)
        rank = (STATUS_RANK[c.status], c.avios, c.layover_min)
        if cur is None or rank < (STATUS_RANK[cur.status], cur.avios, cur.layover_min):
            best[key] = c
    for key, c in best.items():
        c.options = counts[key]
    return list(best.values())
