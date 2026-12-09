"""Build small synthetic indexes without a browser."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

from qrsearch.client import QatarClient, SearchResult
from qrsearch.config import Config, GroupConfig
from qrsearch.db import DB
from qrsearch.models import AwardOffer, Segment

TODAY = date.today()


def day(offset: int) -> date:
    return TODAY + timedelta(days=offset)


def make_cfg(tmp_path: Path, *, origins=("JFK",), destinations=("BKK",), start: int = 10, days: int = 3,
             mode: str = "legs", verify: bool = True, cabins=("business",)) -> Config:
    cfg = Config(root=tmp_path)
    cfg.data_dir = tmp_path / "data"
    cfg.groups = [GroupConfig(name="g", origins=list(origins), destinations=list(destinations), mode=mode,
                              verify=verify, cabins=list(cabins), start=day(start).isoformat(),
                              end=day(start + days - 1).isoformat())]
    return cfg


def seg(flight: str, origin: str, dest: str, dep: str, arr: str) -> Segment:
    return Segment(origin, dest, dep, arr, carrier=flight[:2], flight_number=flight[2:])


def leg(flight: str, origin: str, dest: str, d: date, dep: str, arr: str, arr_days: int = 0, dep_off: str = "+03:00",
        arr_off: str = "+03:00") -> Segment:
    a = d + timedelta(days=arr_days)
    return seg(flight, origin, dest, f"{d.isoformat()}T{dep}:00{dep_off}", f"{a.isoformat()}T{arr}:00{arr_off}")


def offer(segments: list[Segment], avios: int, *, cabin: str = "business", tier: str = "saver", seats: int | None = 2,
          taxes: float | None = 286.5) -> AwardOffer:
    first, last = segments[0], segments[-1]
    label = f"{cabin.title()} {'Off-Peak' if tier == 'saver' else 'Flexi'}"
    return AwardOffer(origin=first.origin, destination=last.destination, date=(first.departure or "")[:10], cabin=cabin,
                      segments=segments, avios=avios, taxes=taxes, currency="USD", seats=seats, fare_label=label,
                      tier=tier, tier_source="label", segment_cabins=[cabin] * len(segments))


def store(cfg: Config, db: DB, origin: str, dest: str, d: date, offers: list[AwardOffer], *,
          cabin: str = "business", purpose: str | None = None) -> SearchResult:
    """Record a finished search exactly as the client does after a real one."""
    client = QatarClient(None, cfg, db)  # type: ignore[arg-type]
    sid = db.start_search("offers", origin, dest, d.isoformat(), cabin, purpose=purpose)
    r = SearchResult("offers", origin, dest, d.isoformat(), cabin, method="api",
                     status="ok" if offers else "empty", offers=offers)
    r.search_id = sid
    client._store_offers(sid, r)
    return r


# A JFK -> DOH -> BKK day as Qatar flies it (Doha local times at the hub).
def jfk_doh(d: date, saver: bool = True) -> list[AwardOffer]:
    out = [offer([leg("QR704", "JFK", "DOH", d, "21:05", "17:00", 1, "-05:00", "+03:00")], 70000),
           offer([leg("QR702", "JFK", "DOH", d, "10:40", "06:40", 1, "-05:00", "+03:00")], 70000)]
    for o in out:
        if not saver:
            o.tier, o.avios, o.fare_label = "flexi", 140000, "Business Flexi"
    return out


def doh_bkk(d: date, saver: bool = True) -> list[AwardOffer]:
    out = [offer([leg("QR830", "DOH", "BKK", d, "19:35", "06:15", 1, "+03:00", "+07:00")], 40000),
           offer([leg("QR832", "DOH", "BKK", d, "08:10", "18:50", 0, "+03:00", "+07:00")], 40000)]
    for o in out:
        if not saver:
            o.tier, o.avios, o.fare_label = "flexi", 80000, "Business Flexi"
    return out


def through(d: date, legs: tuple[str, str] = ("QR704", "QR830"), avios: int = 90000) -> AwardOffer:
    a = [s for o in jfk_doh(d) for s in o.segments if s.flight == legs[0]][0]
    arr_day = date.fromisoformat(a.arrival[:10])
    b = [s for o in doh_bkk(arr_day) for s in o.segments if s.flight == legs[1]][0]
    return offer([a, b], avios)
