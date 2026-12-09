"""Read the index: saver results, per-route day grids and coverage."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta

from .airports import HUB
from .config import CABINS, Config, GroupConfig
from .db import DB, parse_iso, utcnow
from .planner import selected_groups, ttl_hours
from .routes import date_window, daterange, od_pairs, routes_for_group
from .stitch import STATUS_RANK, Connection, stitch


@dataclass
class Result:
    date: str
    origin: str
    destination: str
    cabin: str
    status: str  # confirmed | likely | split (see stitch.py)
    avios: int | None
    taxes: float | None
    currency: str | None
    seats: int | None
    flights: str
    via: str
    departure: str | None
    arrival: str | None
    duration_min: int | None
    tier: str
    fare_label: str | None
    checked_at: str
    avios_is_sum: bool = False  # likely/split connections: the two legs' prices added up
    layover_min: int | None = None
    mixed_cabin: bool = False
    options: int = 1

    def as_dict(self) -> dict:
        return asdict(self)


def _from_offer(r: sqlite3.Row) -> Result:
    return Result(
        date=r["date"], origin=r["origin"], destination=r["destination"], cabin=r["snapshot_cabin"] or r["cabin"],
        status="confirmed", avios=r["avios"], taxes=r["taxes"], currency=r["currency"], seats=r["seats"],
        flights=r["flights"] or "", via=r["via"] or "", departure=r["departure"], arrival=r["arrival"],
        duration_min=r["duration_min"], tier=r["tier"], fare_label=r["fare_label"], checked_at=r["checked_at"],
        mixed_cabin=bool(r["mixed_cabin"]),
    )


def _from_connection(c: Connection) -> Result:
    a, b = c.leg1, c.leg2
    taxes = None
    if a["taxes"] is not None and b["taxes"] is not None and a["currency"] == b["currency"]:
        taxes = float(a["taxes"]) + float(b["taxes"])
    duration = None
    dep, arr = a["departure"], b["arrival"]
    if a["duration_min"] is not None and b["duration_min"] is not None:
        duration = int(a["duration_min"]) + c.layover_min + int(b["duration_min"])
    via = "-".join(x for x in (a["via"], c.hub, b["via"]) if x)
    return Result(
        date=c.date, origin=c.origin, destination=c.destination, cabin=c.cabin, status=c.status, avios=c.avios,
        taxes=taxes, currency=a["currency"], seats=c.seats, flights=c.flights, via=via, departure=dep,
        arrival=arr, duration_min=duration, tier="saver", fare_label=None, checked_at=c.checked_at,
        avios_is_sum=True, layover_min=c.layover_min, options=c.options,
    )


def scope(cfg: Config, *, origins: list[str] | None = None, destinations: list[str] | None = None,
          groups: list[str] | None = None) -> tuple[list[str], list[str], set[str]]:
    """Origins, destinations and hubs to look at: the given ones, else those of the configured groups."""
    sel = selected_groups(cfg, groups)
    hubs = {g.hub for g in sel if g.mode == "legs"} or {HUB}
    if origins is None or destinations is None:
        pairs = [p for g in sel for p in od_pairs(cfg, g)]
        if origins is None:
            origins = sorted({p[0] for p in pairs})
        if destinations is None:
            destinations = sorted({p[1] for p in pairs})
    return origins, destinations, hubs


def find(cfg: Config, db: DB, *, origins: list[str], destinations: list[str], cabin: str | None = None,
         start: str | None = None, end: str | None = None, min_seats: int | None = None,
         max_avios: int | None = None, all_tiers: bool = False, include_likely: bool = True,
         include_split: bool = False, all_options: bool = False, hubs: set[str] | None = None) -> list[Result]:
    """Saver availability from origins to destinations.

    Combines end-to-end search results ("confirmed") with connections stitched
    from indexed legs ("likely", and "split" when asked). By default one row
    per route, date and cabin (the best option; ``options`` counts them all).
    """
    hubs = hubs if hubs is not None else {HUB}
    out: list[Result] = []
    for c in ([cabin] if cabin else list(CABINS)):
        for row in db.latest_offers(origins=origins, destinations=destinations, cabin=c, start=start, end=end,
                                    tier=None if all_tiers else "saver", min_seats=min_seats, max_avios=max_avios):
            if row["avios"]:
                out.append(_from_offer(row))
        if not (include_likely or include_split):
            continue
        for hub in sorted(hubs):
            for conn in stitch(db, cfg, origins=origins, destinations=destinations, hub=hub, cabin=c, start=start,
                               end=end, min_seats=min_seats, verify=True):
                if conn.status == "confirmed":
                    continue  # already listed from the end-to-end search
                if (conn.status == "likely" and not include_likely) or (conn.status == "split" and not include_split):
                    continue
                if max_avios and conn.avios > max_avios:
                    continue
                out.append(_from_connection(conn))
    if not all_options:
        out = _best(out)
    out.sort(key=lambda r: (r.date, r.origin, r.destination, r.cabin, STATUS_RANK.get(r.status, 9), r.avios or 0))
    return out


def _rank(r: Result) -> tuple:
    return (STATUS_RANK.get(r.status, 9), 0 if r.tier == "saver" else 1, r.avios or 1 << 40, r.duration_min or 1 << 20)


def _best(results: list[Result]) -> list[Result]:
    groups: dict[tuple[str, str, str, str], list[Result]] = defaultdict(list)
    for r in results:
        groups[(r.origin, r.destination, r.date, r.cabin)].append(r)
    out = []
    for rows in groups.values():
        best = min(rows, key=_rank)
        best.options = sum(r.options for r in rows)
        out.append(best)
    return out


# ---------------------------------------------------------------------------- day grids


@dataclass
class Day:
    date: str
    status: str  # confirmed | likely | split | none (searched, no saver) | unknown (not searched yet)
    avios: int | None = None
    seats: int | None = None
    avios_is_sum: bool = False


def route_days(cfg: Config, db: DB, origin: str, destination: str, cabin: str, start: date, end: date,
               hub: str = HUB) -> list[Day]:
    results = find(cfg, db, origins=[origin], destinations=[destination], cabin=cabin, start=start.isoformat(),
                   end=end.isoformat(), include_split=True, hubs={hub})
    best = {r.date: r for r in results}
    snaps = db.snapshot_times()
    days = []
    for d in daterange(start, end):
        ds = d.isoformat()
        r = best.get(ds)
        if r is not None:
            days.append(Day(ds, r.status, r.avios, r.seats, r.avios_is_sum))
            continue
        searched = (origin, destination, ds, cabin) in snaps or (
            origin != hub and destination != hub and (origin, hub, ds, cabin) in snaps
            and (hub, destination, ds, cabin) in snaps)
        days.append(Day(ds, "none" if searched else "unknown"))
    return days


# ---------------------------------------------------------------------------- coverage


@dataclass
class Coverage:
    group: str
    routes: int
    route_dates: int
    searched: int
    fresh: int
    with_saver: int

    @property
    def never(self) -> int:
        return self.route_dates - self.searched


def coverage(cfg: Config, db: DB, g: GroupConfig, today: date | None = None,
             now: datetime | None = None) -> Coverage:
    today = today or date.today()
    now = now or utcnow()
    start, end = date_window(cfg, g, today)
    snaps = db.snapshot_times()
    open_ = db.saver_open_set()
    routes = routes_for_group(cfg, g)
    total = searched = fresh = saver = 0
    for r in routes:
        for cabin in g.cabins:
            for d in daterange(start, end):
                total += 1
                ds = d.isoformat()
                ts = snaps.get((r.origin, r.destination, ds, cabin))
                if ts is None:
                    continue
                searched += 1
                dt = parse_iso(ts)
                if dt is not None and (now - dt) < timedelta(hours=ttl_hours(cfg, d, today)):
                    fresh += 1
                if (r.origin, r.destination, ds, cabin) in open_:
                    saver += 1
    return Coverage(g.name, len(routes), total, searched, fresh, saver)
